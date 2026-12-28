# Low level unix utility functions
#
# Copyright (C) 2016-2026  Kevin O'Connor <kevin@koconnor.net>
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import sys, logging, json, time, unicodedata, math, traceback
import os, pty, fcntl, termios, signal, subprocess, shlex


######################################################################
# Low-level Unix commands
######################################################################

# Return the SIGINT interrupt handler back to the OS default
def fix_sigint():
    signal.signal(signal.SIGINT, signal.SIG_DFL)
fix_sigint()

# Set a file-descriptor as non-blocking
def set_nonblock(fd):
    fcntl.fcntl(fd, fcntl.F_SETFL
                , fcntl.fcntl(fd, fcntl.F_GETFL) | os.O_NONBLOCK)

# Clear HUPCL flag
def clear_hupcl(fd):
    attrs = termios.tcgetattr(fd)
    attrs[2] = attrs[2] & ~termios.HUPCL
    try:
        termios.tcsetattr(fd, termios.TCSADRAIN, attrs)
    except termios.error:
        pass

# Support for creating a pseudo-tty for emulating a serial port
def create_pty(ptyname):
    mfd, sfd = pty.openpty()
    try:
        os.unlink(ptyname)
    except os.error:
        pass
    filename = os.ttyname(sfd)
    os.chmod(filename, 0o660)
    os.symlink(filename, ptyname)
    set_nonblock(mfd)
    old = termios.tcgetattr(mfd)
    old[3] = old[3] & ~termios.ECHO
    termios.tcsetattr(mfd, termios.TCSADRAIN, old)
    return mfd


######################################################################
# String parsing helpers
######################################################################

# Verify a string does not contain control characters
def safe_str(s):
    s = str(s)
    if s.isalnum():
        return s
    ucat = unicodedata.category
    if any([ucat(c).startswith('C') for c in s]):
        raise ValueError("Invalid control character in string")
    return s

# Same as safe_str() but for python2
def safe_str_python2(s):
    s = str(s)
    if s.isalnum():
        return s
    us = s.decode('utf-8')
    ucat = unicodedata.category
    if any([ucat(c).startswith('C') for c in us]):
        raise ValueError("Invalid control character in string")
    return s

# Verify a float is finite
def finite_float(v):
    v = float(v)
    if not math.isfinite(v):
        raise ValueError("Not a finite float")
    return v

# Same as finite_float() but for python2
def finite_float_python2(v):
    v = float(v)
    if math.isinf(v) or math.isnan(v):
        raise ValueError("Not a finite float")
    return v

if sys.version_info.major < 3:
    safe_str = safe_str_python2
    finite_float = finite_float_python2


######################################################################
# Helper code for extracting mcu build info
######################################################################

def _try_read_file(filename, maxsize=32*1024):
    try:
        with open(filename, 'r') as f:
            return f.read(maxsize)
    except (IOError, OSError) as e:
        logging.debug("Exception on read %s: %s", filename,
                      traceback.format_exc())
        return None

def dump_file_stats(build_dir, filename):
    fname = os.path.join(build_dir, filename)
    try:
        mtime = os.path.getmtime(fname)
        fsize = os.path.getsize(fname)
        timestr = time.asctime(time.localtime(mtime))
        logging.info("Build file %s(%d): %s", fname, fsize, timestr)
    except:
        logging.info("No build file %s", fname)

# Try to log information on the last mcu build
def dump_mcu_build():
    build_dir = os.path.join(os.path.dirname(__file__), '..')
    # Try to log last mcu config
    dump_file_stats(build_dir, '.config')
    data = _try_read_file(os.path.join(build_dir, '.config'))
    if data is not None:
        logging.info("========= Last MCU build config =========\n%s"
                     "=======================", data)
    # Try to log last mcu build version
    dump_file_stats(build_dir, 'out/klipper.dict')
    try:
        data = _try_read_file(os.path.join(build_dir, 'out/klipper.dict'))
        data = json.loads(data)
        logging.info("Last MCU build version: %s", data.get('version', ''))
        logging.info("Last MCU build tools: %s", data.get('build_versions', ''))
        cparts = ["%s=%s" % (k, v) for k, v in data.get('config', {}).items()]
        logging.info("Last MCU build config: %s", " ".join(cparts))
    except:
        pass
    dump_file_stats(build_dir, 'out/klipper.elf')


######################################################################
# Python2 wrapper hacks
######################################################################

def setup_python2_wrappers():
    if sys.version_info.major >= 3:
        return
    # Add module hacks so that common Python3 module imports work in Python2
    import ConfigParser, Queue, io, StringIO, time
    sys.modules["configparser"] = ConfigParser
    sys.modules["queue"] = Queue
    io.StringIO = StringIO.StringIO
    time.process_time = time.clock
setup_python2_wrappers()


######################################################################
# Python3 hacks
######################################################################

def setup_multiprocess_fork_method():
    if sys.version_info.major < 3:
        return
    if sys.version_info.major >= 3 and sys.version_info.minor < 14:
        return
    import multiprocessing
    multiprocessing.set_start_method("fork")
setup_multiprocess_fork_method()


######################################################################
# General system and software information
######################################################################

def get_cpu_info():
    data = _try_read_file('/proc/cpuinfo', maxsize=1024*1024)
    if data is None:
        return "?"
    lines = [l.split(':', 1) for l in data.split('\n')]
    lines = [(l[0].strip(), l[1].strip()) for l in lines if len(l) == 2]
    core_count = [k for k, v in lines].count("processor")
    model_name = dict(lines).get("model name", "?")
    return "%d core %s" % (core_count, model_name)

def get_device_info():
    data = _try_read_file('/proc/device-tree/model')
    if data is None:
        data = _try_read_file("/sys/class/dmi/id/product_name")
        if data is None:
            return "?"
    return data.rstrip(' \0').strip()

def get_linux_version():
    data = _try_read_file('/proc/version')
    if data is None:
        return "?"
    return data.strip()

def get_version_from_file(klippy_src):
    data = _try_read_file(os.path.join(klippy_src, '.version'))
    if data is None:
        return "?"
    return data.rstrip()

def _get_repo_info(gitdir):
    repo_info = {"branch": "?", "remote": "?", "url": "?"}
    prog_branch = ('git', '-C', gitdir, 'branch', '--no-color')
    try:
        process = subprocess.Popen(prog_branch, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE)
        branch_list, err = process.communicate()
        retcode = process.wait()
        if retcode != 0:
            logging.debug("Error running git branch: %s", err)
            return repo_info
        lines = str(branch_list.strip().decode()).split("\n")
        for line in lines:
            if line[0] == "*":
                repo_info["branch"] = line[1:].strip()
                break
        else:
            logging.debug("Unable to find current branch:\n%s", branch_list)
            return repo_info
        if repo_info["branch"].startswith("(HEAD detached"):
            parts = repo_info["branch"].strip("()").split()[-1].split("/", 1)
            if len(parts) != 2:
                return repo_info
            repo_info["remote"] = parts[0]
        else:
            key = "branch.%s.remote" % (repo_info["branch"],)
            prog_config = ('git', '-C', gitdir, 'config', '--get', key)
            process = subprocess.Popen(prog_config, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE)
            remote_info, err = process.communicate()
            retcode = process.wait()
            if retcode != 0:
                logging.debug("Error running git config: %s", err)
                return repo_info
            repo_info["remote"] = str(remote_info.strip().decode())
        prog_remote_url = (
            'git', '-C', gitdir, 'remote', 'get-url', repo_info["remote"])
        process = subprocess.Popen(prog_remote_url, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE)
        remote_url, err = process.communicate()
        retcode = process.wait()
        if retcode != 0:
            logging.debug("Error running git remote get-url: %s", err)
            return repo_info
        repo_info["url"] = str(remote_url.strip().decode())
    except:
        logging.debug("Error fetching repo info: %s", traceback.format_exc())
    return repo_info

def get_git_version(from_file=True):
    git_info = {
        "version": "?",
        "file_status": [],
        "branch": "?",
        "remote": "?",
        "url": "?"
    }
    klippy_src = os.path.dirname(__file__)

    # Obtain version info from "git" program
    gitdir = os.path.join(klippy_src, '..')
    prog_desc = ('git', '-C', gitdir, 'describe', '--always',
                 '--tags', '--long', '--dirty')
    prog_status = ('git', '-C', gitdir, 'status', '--porcelain', '--ignored',
                   '--untracked-files=all')
    try:
        process = subprocess.Popen(prog_desc, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE)
        ver, err = process.communicate()
        retcode = process.wait()
        if retcode == 0:
            git_info["version"] = str(ver.strip().decode())
            process = subprocess.Popen(prog_status, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE)
            stat, err = process.communicate()
            status = [l.split(None, 1)
                      for l in str(stat.strip().decode()).split('\n')]
            retcode = process.wait()
            if retcode == 0:
                git_info["file_status"] = status
            else:
                logging.debug("Error getting git status: %s", err)
            git_info.update(_get_repo_info(gitdir))
            return git_info
        else:
            logging.debug("Error getting git version: %s", err)
    except:
        logging.debug("Exception on run: %s", traceback.format_exc())

    if from_file:
        git_info["version"] = get_version_from_file(klippy_src)
    return git_info
