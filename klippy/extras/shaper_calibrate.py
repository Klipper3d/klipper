# Automatic calibration of input shapers
#
# Copyright (C) 2020-2024  Dmitry Butyugin <dmbutyugin@google.com>
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import collections, importlib, logging, math, multiprocessing, traceback
shaper_defs = importlib.import_module('.shaper_defs', 'extras')

MIN_FREQ = 5.
MAX_FREQ = 200.
WINDOW_T_SEC = 0.5
MAX_SHAPER_FREQ = 150.

TEST_DAMPING_RATIOS=[0.075, 0.1, 0.15]

AUTOTUNE_SHAPERS = ['zv', 'mzv', 'ei', '2hump_ei', '3hump_ei']

######################################################################
# Frequency response calculation and shaper auto-tuning
######################################################################

class CalibrationData:
    def __init__(self, name, freq_bins, psd_sum, psd_x, psd_y, psd_z):
        self.name = name
        self.freq_bins = freq_bins
        self.psd_sum = psd_sum
        self.psd_x = psd_x
        self.psd_y = psd_y
        self.psd_z = psd_z
        self._psd_list = [self.psd_sum, self.psd_x, self.psd_y, self.psd_z]
        self._psd_map = {'x': self.psd_x, 'y': self.psd_y, 'z': self.psd_z,
                         'all': self.psd_sum}
        self._normalized = False
        self.data_sets = []
    def add_data(self, other):
        self.data_sets.extend(other.get_datasets())
    def set_numpy(self, numpy):
        self.numpy = numpy
    def normalize_to_frequencies(self):
        if not self._normalized:
            for psd in self._psd_list:
                if psd is None:
                    continue
                # Avoid division by zero errors
                psd /= self.freq_bins + .1
                # Remove low-frequency noise
                low_freqs = self.freq_bins < 2. * MIN_FREQ
                psd[low_freqs] *= self.numpy.exp(
                        -(2. * MIN_FREQ / (
                            self.freq_bins[low_freqs] + .1))**2 + 1.)
            self._normalized = True
        for other in self.data_sets:
            other.normalize_to_frequencies()
    def get_psd(self, axis='all'):
        return self._psd_map[axis]
    def get_datasets(self):
        return [self] + self.data_sets


CalibrationResult = collections.namedtuple(
        'CalibrationResult',
        ('name', 'freq', 'freq_bins', 'vals', 'vibrs',
         'smoothing', 'score', 'max_accel'))

class ShaperCalibrate:
    def __init__(self, printer):
        self.printer = printer
        self.error = printer.command_error if printer else Exception
        try:
            self.numpy = importlib.import_module('numpy')
        except ImportError:
            raise self.error(
                    "Failed to import `numpy` module, make sure it was "
                    "installed via `~/klippy-env/bin/pip install` (refer to "
                    "docs/Measuring_Resonances.md for more details).")

    def background_process_exec(self, method, args):
        if self.printer is None:
            return method(*args)
        import queuelogger
        parent_conn, child_conn = multiprocessing.Pipe()
        def wrapper():
            queuelogger.clear_bg_logging()
            try:
                res = method(*args)
            except:
                child_conn.send((True, traceback.format_exc()))
                child_conn.close()
                return
            if isinstance(res, list):
                child_conn.send((True, None))
                for el in res:
                    child_conn.send((False, el))
                child_conn.send((True, None))
            else:
                child_conn.send((False, res))
            child_conn.close()
        # Start a process to perform the calculation
        calc_proc = multiprocessing.Process(target=wrapper)
        calc_proc.daemon = True
        calc_proc.start()
        # Wait for the process to finish
        reactor = self.printer.get_reactor()
        gcode = self.printer.lookup_object("gcode")
        eventtime = last_report_time = reactor.monotonic()
        while calc_proc.is_alive() and not parent_conn.poll():
            if eventtime > last_report_time + 5.:
                last_report_time = eventtime
                gcode.respond_info("Wait for calculations..", log=False)
            eventtime = reactor.pause(eventtime + .1)
        # Return results
        status, recv = parent_conn.recv()
        if recv is None:
            res = []
            while True:
                status, recv = parent_conn.recv()
                if status:
                    break
                res.append(recv)
        else:
            res = recv
        if status and recv is not None:
            raise self.error("Error in remote calculation: %s" % (recv,))
        calc_proc.join()
        parent_conn.close()
        return res

    def _split_into_windows(self, x, window_size, overlap):
        # Memory-efficient algorithm to split an input 'x' into a series
        # of overlapping windows
        step_between_windows = window_size - overlap
        n_windows = (x.shape[-1] - overlap) // step_between_windows
        shape = (window_size, n_windows)
        strides = (x.strides[-1], step_between_windows * x.strides[-1])
        return self.numpy.lib.stride_tricks.as_strided(
                x, shape=shape, strides=strides, writeable=False)

    def _psd(self, x, fs, nfft):
        # Calculate power spectral density (PSD) using Welch's algorithm
        np = self.numpy
        window = np.kaiser(nfft, 6.)
        # Compensation for windowing loss
        scale = 1.0 / (window**2).sum()

        # Split into overlapping windows of size nfft
        overlap = nfft // 2
        x = self._split_into_windows(x, nfft, overlap)

        # First detrend, then apply windowing function
        x = window[:, None] * (x - np.mean(x, axis=0))

        # Calculate frequency response for each window using FFT
        result = np.fft.rfft(x, n=nfft, axis=0)
        result = np.conjugate(result) * result
        result *= scale / fs
        # For one-sided FFT output the response must be doubled, except
        # the last point for unpaired Nyquist frequency (assuming even nfft)
        # and the 'DC' term (0 Hz)
        result[1:-1,:] *= 2.

        # Welch's algorithm: average response over windows
        psd = result.real.mean(axis=-1)

        # Calculate the frequency bins
        freqs = np.fft.rfftfreq(nfft, 1. / fs)
        return freqs, psd

    def calc_freq_response(self, name, raw_values):
        np = self.numpy
        if raw_values is None:
            return None
        if isinstance(raw_values, np.ndarray):
            data = raw_values
        else:
            samples = raw_values.get_samples()
            if not samples:
                return None
            data = np.array(samples)

        N = data.shape[0]
        T = data[-1,0] - data[0,0]
        SAMPLING_FREQ = N / T
        # Round up to the nearest power of 2 for faster FFT
        M = 1 << int(SAMPLING_FREQ * WINDOW_T_SEC - 1).bit_length()
        if N <= M:
            return None

        # Calculate PSD (power spectral density) of vibrations per
        # frequency bins (the same bins for X, Y, and Z)
        fx, px = self._psd(data[:,1], SAMPLING_FREQ, M)
        fy, py = self._psd(data[:,2], SAMPLING_FREQ, M)
        fz, pz = self._psd(data[:,3], SAMPLING_FREQ, M)
        return CalibrationData(name, fx, px+py+pz, px, py, pz)

    def process_accelerometer_data(self, name, data):
        calibration_data = self.background_process_exec(
                self.calc_freq_response, (name, data))
        if calibration_data is None:
            raise self.error(
                    "Internal error processing accelerometer data %s" % (data,))
        calibration_data.set_numpy(self.numpy)
        return calibration_data

    def _estimate_shaper(self, shaper, test_damping_ratio, test_freqs):
        np = self.numpy

        A, T = np.array(shaper[0]), np.array(shaper[1])
        inv_D = 1. / A.sum()

        omega = 2. * math.pi * test_freqs
        damping = test_damping_ratio * omega
        omega_d = omega * math.sqrt(1. - test_damping_ratio**2)
        W = A * np.exp(np.outer(-damping, (T[-1] - T)))
        S = W * np.sin(np.outer(omega_d, T))
        C = W * np.cos(np.outer(omega_d, T))
        return np.sqrt(S.sum(axis=1)**2 + C.sum(axis=1)**2) * inv_D

    def _estimate_remaining_vibrations(self, shaper, test_damping_ratio,
                                       freq_bins, psd):
        vals = self._estimate_shaper(shaper, test_damping_ratio, freq_bins)
        # The input shaper can only reduce the amplitude of vibrations by
        # SHAPER_VIBRATION_REDUCTION times, so all vibrations below that
        # threshold can be igonred
        vibr_threshold = psd.max() / shaper_defs.SHAPER_VIBRATION_REDUCTION
        remaining_vibrations = self.numpy.maximum(
                vals * psd - vibr_threshold, 0).sum()
        all_vibrations = self.numpy.maximum(psd - vibr_threshold, 0).sum()
        return (remaining_vibrations / all_vibrations, vals)

    def _get_shaper_smoothing(self, shaper, accel=5000, scv=5.):
        half_accel = accel * .5

        A, T = shaper
        inv_D = 1. / sum(A)
        n = len(T)
        # Calculate input shaper shift
        ts = sum([A[i] * T[i] for i in range(n)]) * inv_D

        # Calculate offset for 90 and 180 degrees turn
        offset_90 = offset_180 = 0.
        for i in range(n):
            if T[i] >= ts:
                # Calculate offset for one of the axes
                offset_90 += A[i] * (scv + half_accel * (T[i]-ts)) * (T[i]-ts)
            offset_180 += A[i] * half_accel * (T[i]-ts)**2
        offset_90 *= inv_D * math.sqrt(2.)
        offset_180 *= inv_D
        return max(offset_90, offset_180)

    def fit_shaper(self, shaper_name, calibration_data, shaper_freqs,
                   damping_ratio, scv, max_smoothing, max_vibrations,
                   test_damping_ratios, max_freq):
        np = self.numpy

        damping_ratio = damping_ratio or shaper_defs.DEFAULT_DAMPING_RATIO
        test_damping_ratios = test_damping_ratios or TEST_DAMPING_RATIOS

        if not shaper_freqs:
            shaper_freqs = (None, None, None)
        if isinstance(shaper_freqs, tuple):
            freq_end = shaper_freqs[1] or MAX_SHAPER_FREQ
            freq_start = min(shaper_freqs[0] or
                             shaper_defs.get_shaper_cfg(shaper_name).min_freq,
                             freq_end - 1e-7)
            freq_step = shaper_freqs[2] or .2
            test_freqs = np.arange(freq_start, freq_end, freq_step)
        else:
            test_freqs = np.array(shaper_freqs)

        max_freq = max(max_freq or MAX_FREQ, test_freqs.max())

        best_res = None
        results = []
        min_freq = max_freq
        for data in calibration_data.get_datasets():
            min_freq = min(min_freq, data.freq_bins.min())
        for test_freq in test_freqs[::-1]:
            shaper_vibrations = 0.
            shaper = shaper_defs.init_shaper(shaper_name, test_freq,
                                             damping_ratio)
            shaper_smoothing = self._get_shaper_smoothing(shaper, scv=scv)
            if max_smoothing and shaper_smoothing > max_smoothing and best_res:
                return [best_res] + results
            max_accel = self.find_shaper_max_accel(shaper, scv)
            all_shaper_vals = []

            for data in calibration_data.get_datasets():
                freq_bins = data.freq_bins
                psd = data.psd_sum[freq_bins <= max_freq]
                freq_bins = freq_bins[freq_bins <= max_freq]

                shaper_vals = np.zeros(shape=freq_bins.shape)
                # Exact damping ratio of the printer is unknown, pessimizing
                # remaining vibrations over possible damping values
                for dr in test_damping_ratios:
                    vibrations, vals = self._estimate_remaining_vibrations(
                            shaper, dr, freq_bins, psd)
                    shaper_vals = np.maximum(shaper_vals, vals)
                    if vibrations > shaper_vibrations:
                        shaper_vibrations = vibrations
                all_shaper_vals.append((freq_bins, shaper_vals))
            # The score trying to minimize vibrations, but also accounting
            # the growth of smoothing. The formula itself does not have any
            # special meaning, it simply shows good results on real user data
            shaper_score = shaper_smoothing * (shaper_vibrations**1.5 +
                                               shaper_vibrations * .2 + .01)
            shaper_freq_bins = np.arange(min_freq, max_freq, 0.2)
            shaper_vals = np.zeros(shape=shaper_freq_bins.shape)
            for freq_bins, vals in all_shaper_vals:
                shaper_vals = np.maximum(
                        shaper_vals, np.interp(shaper_freq_bins,
                                               freq_bins, vals))
            results.append(
                    CalibrationResult(
                        name=shaper_name, freq=test_freq,
                        freq_bins=shaper_freq_bins, vals=shaper_vals,
                        vibrs=shaper_vibrations, smoothing=shaper_smoothing,
                        score=shaper_score, max_accel=max_accel))
            if best_res is None or best_res.vibrs > results[-1].vibrs:
                # The current frequency is better for the shaper.
                best_res = results[-1]
        # Try to find an 'optimal' shapper configuration: the one that is not
        # much worse than the 'best' one, but gives much less smoothing
        selected = best_res
        for res in results[::-1]:
            if res.vibrs < best_res.vibrs * 1.1 + .0005 and (
                    res.score < selected.score
                    or (max_vibrations is not None and
                        best_res.vibrs > max_vibrations)):
                selected = res
        return [selected] + results

    def _bisect(self, func):
        left = right = 1.
        if not func(1e-9):
            return 0.
        while not func(left):
            right = left
            left *= .5
        if right == left:
            while func(right):
                right *= 2.
        while right - left > 1e-8:
            middle = (left + right) * .5
            if func(middle):
                left = middle
            else:
                right = middle
        return left

    def find_shaper_max_accel(self, shaper, scv):
        # Just some empirically chosen value which produces good projections
        # for max_accel without much smoothing
        TARGET_SMOOTHING = 0.12
        max_accel = self._bisect(lambda test_accel: self._get_shaper_smoothing(
            shaper, test_accel, scv) <= TARGET_SMOOTHING)
        return max_accel

    def find_best_shaper(self, calibration_data, shapers=None,
                         damping_ratio=None, scv=None, shaper_freqs=None,
                         max_smoothing=None, max_vibrations=None,
                         test_damping_ratios=None, max_freq=None, logger=None):
        best_shaper = None
        all_shapers = []
        shapers = shapers or AUTOTUNE_SHAPERS
        for shaper_name in shapers:
            shaper_cfg = shaper_defs.get_shaper_cfg(shaper_name)
            if shaper_defs.get_shaper_cfg(shaper_name) is None:
                if logger is not None:
                    logger("Unknown shaper %s" % shaper_name)
                continue
            try:
                shaper_defs.init_shaper(shaper_name, shaper_cfg.min_freq,
                                        shaper_defs.DEFAULT_DAMPING_RATIO)
            except Exception as e:
                if logger is not None:
                    logger("Cannot initialize shaper %s: %s" % (shaper_name,
                                                                str(e)))
                    continue
            fit_results = self.background_process_exec(self.fit_shaper, (
                shaper_name, calibration_data, shaper_freqs, damping_ratio,
                scv, max_smoothing, max_vibrations, test_damping_ratios,
                max_freq))
            shaper = fit_results[0]
            results = fit_results[1:]
            if (best_shaper is None or shaper.score * 1.2 < best_shaper.score or
                    (shaper.score * 1.05 < best_shaper.score and
                        shaper.smoothing * 1.1 < best_shaper.smoothing) or
                    (max_vibrations is not None and
                     best_shaper.vibrs > max_vibrations and
                        shaper.vibrs < best_shaper.vibrs)):
                # Either the shaper significantly improves the score (by 20%),
                # or it improves the score and smoothing (by 5% and 10% resp.),
                # or the previous shaper was giving more remaining vibrations
                # and the current one improves them.
                best_shaper = shaper
            for s in results[::-1]:
                if s.vibrs < best_shaper.vibrs and \
                        s.smoothing < best_shaper.smoothing:
                    best_shaper = shaper = s
            if logger is not None:
                logger("Fitted shaper '%s' frequency = %.1f Hz "
                       "(vibrations = %.1f%%, smoothing ~= %.3f)" % (
                           shaper.name, shaper.freq, shaper.vibrs * 100.,
                           shaper.smoothing))
                logger("To avoid too much smoothing with '%s', suggested "
                       "max_accel <= %.0f mm/sec^2" % (
                           shaper.name, round(shaper.max_accel / 100.) * 100.))
            all_shapers.append(shaper)
        if best_shaper.name == 'zv':
            for tuned_shaper in all_shapers:
                if tuned_shaper.name != 'zv' and \
                        tuned_shaper.vibrs * 1.1 < best_shaper.vibrs:
                    best_shaper = tuned_shaper
                    break
        return best_shaper, all_shapers

    def save_params(self, configfile, axis, shaper_name, shaper_freq):
        if axis == 'xy':
            self.save_params(configfile, 'x', shaper_name, shaper_freq)
            self.save_params(configfile, 'y', shaper_name, shaper_freq)
        else:
            configfile.set('input_shaper', 'shaper_type_'+axis, shaper_name)
            configfile.set('input_shaper', 'shaper_freq_'+axis,
                           '%.1f' % (shaper_freq,))

    def apply_params(self, input_shaper, axis, shaper_name, shaper_freq):
        if axis == 'xy':
            self.apply_params(input_shaper, 'x', shaper_name, shaper_freq)
            self.apply_params(input_shaper, 'y', shaper_name, shaper_freq)
            return
        gcode = self.printer.lookup_object("gcode")
        axis = axis.upper()
        input_shaper.cmd_SET_INPUT_SHAPER(gcode.create_gcode_command(
                "SET_INPUT_SHAPER", "SET_INPUT_SHAPER", {
                    "SHAPER_TYPE_" + axis: shaper_name,
                    "SHAPER_FREQ_" + axis: shaper_freq}))

    def _escape_for_csv(self, name):
        name = name.replace('"', '""')
        if ',' in name:
            return '"' + name + '"'
        return name

    def save_calibration_data(self, output, calibration_data, shapers=None,
                              max_freq=None):
        try:
            np = calibration_data.numpy
            datasets = calibration_data.get_datasets()
            max_freq = max_freq or MAX_FREQ
            if len(datasets) > 1:
                if shapers:
                    freq_bins = shapers[0].freq_bins
                else:
                    min_freq = max_freq
                    for data in datasets:
                        min_freq = min(min_freq, data.freq_bins.min())
                    freq_bins = np.arange(min_freq, max_freq, 0.2)
                psd_data_to_write = []
                for data in datasets:
                    psd_data_to_write.append(np.interp(
                        freq_bins, data.freq_bins, data.psd_sum))
            else:
                freq_bins = calibration_data.freq_bins
                psd_data_to_write = [
                        calibration_data.psd_x, calibration_data.psd_y,
                        calibration_data.psd_z, calibration_data.psd_sum]
            with open(output, "w") as csvfile:
                csvfile.write("freq,")
                if len(datasets) > 1:
                    csvfile.write(','.join([self._escape_for_csv(d.name)
                                            for d in datasets]))
                else:
                    csvfile.write("psd_x,psd_y,psd_z,psd_xyz")
                if shapers:
                    csvfile.write(',shapers:')
                    for shaper in shapers:
                        csvfile.write(",%s(%.1f)" % (shaper.name, shaper.freq))
                csvfile.write("\n")
                shaper_vals_to_write = [
                        np.interp(freq_bins, shaper.freq_bins, shaper.vals)
                        for shaper in shapers or []]
                num_freqs = freq_bins.shape[0]
                for i in range(num_freqs):
                    if freq_bins[i] >= max_freq:
                        break
                    csvfile.write("%.1f" % freq_bins[i])
                    for psd in psd_data_to_write:
                        csvfile.write(",%.3e" % psd[i])
                    if shapers:
                        csvfile.write(',')
                        for vals in shaper_vals_to_write:
                            csvfile.write(",%.3f" % (vals[i],))
                    csvfile.write("\n")
        except IOError as e:
            raise self.error("Error writing to file '%s': %s", output, str(e))
