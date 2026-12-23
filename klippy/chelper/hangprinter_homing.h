/*
 * hangprinter_homing.h
 *
 * Finds the nozzle of a Hangprinter whose lines start slack and whose position is unknown, using
 * only what the motor drives offer: a torque command and an incremental encoder per line.
 *
 * Copied byte for byte into ReprapFirmware and Klipper. Plain C, single precision, no allocation,
 * no trigonometry: one tick costs a few thousand float operations and the state fits in about 2 KB.
 *
 * The caller owns time and the drives. Every HPH_TICK_S it hands over the encoder readings and gets
 * back one pulling force per line:
 *
 *   hph_start(&h, &config);
 *   while (hph_tick(&h, turns, 1) == HPH_RUNNING) { apply h.force[]; wait HPH_TICK_S; }
 *   if (h.status == HPH_DONE) { hold every motor; the nozzle is at h.pos, tensioned to h.tension[] }
 *
 * How it knows where it is: encoders only count from wherever they started, so each line has an
 * unknown starting length. But n lines meet in one point that has three coordinates, so every pose
 * visited after the first yields n - 3 equations about those n unknown lengths. A handful of
 * well-spread poses settles them all.
 *
 * How it moves before it knows: a constant set of forces that balances at one point pulls the
 * nozzle towards that point from anywhere, so a wrong position estimate bends the path a little but
 * never makes it run away. Moves are steered by force, never by position, until the nozzle is found.
 */
#ifndef HANGPRINTER_HOMING_H
#define HANGPRINTER_HOMING_H

#include <math.h>
#include <stdbool.h>
#include <stdint.h>
#include <string.h>

#define HPH_MAX_LINES 8
#define HPH_MAX_SAMPLES 14
#define HPH_TICK_S 0.02f
#define HPH_MAX_LATE 5                    /* the motors may pull this many ticks without being checked */

enum hph_status { HPH_RUNNING, HPH_DONE, HPH_FAILED };

enum hph_error {
	HPH_OK,
	HPH_BAD_CONFIG,   /* fewer than four lines, or numbers that make no sense */
	HPH_STUCK_SLACK,  /* a line never stopped winding in: broken, or not attached */
	HPH_RUNAWAY,      /* a line moved further than any homing move asks for: is weight_N right? */
	HPH_NOT_MOVING,   /* the nozzle does not follow, not even with raised forces */
	HPH_NO_FIT,       /* the encoder readings do not fit this machine's anchors */
	HPH_OBSTRUCTED,   /* the nozzle hit something above the bed at the origin */
	HPH_TOO_LATE      /* the caller was held up for more than HPH_MAX_LATE ticks */
};

struct hph_config {
	int n;                                /* number of lines */
	float anchor[HPH_MAX_LINES][3];       /* mm, relative to the origin */
	float origin_length[HPH_MAX_LINES];   /* line length with the nozzle at the origin, mm */
	float mm_per_turn[HPH_MAX_LINES];     /* line paid out per motor turn at the origin length */
	float mm_per_turn2[HPH_MAX_LINES];    /* its change with spool build-up: mm = a t + b t^2 */
	float stretch0[HPH_MAX_LINES];        /* stretch in mm per N at zero length ... */
	float stretch1[HPH_MAX_LINES];        /* ... and per mm of line length on top of that */
	float rotor_kg[HPH_MAX_LINES];        /* spinning motor and spool seen as a mass on the line */
	float weight_N;                       /* mover weight */
	float min_force, max_force;           /* the range of safe line forces, N */
	float hold_force[HPH_MAX_LINES];      /* line forces to end up with near the origin */
	float reach;                          /* how far from the centre to move, mm */
	/* Line lengths for a position. NULL means straight lines to the anchors. */
	void (*lengths)(const void *ctx, const float pos[3], float length[]);
	const void *ctx;
};

struct hph_state {
	const struct hph_config *cfg;
	float force[HPH_MAX_LINES];           /* output: pull this hard, N */
	float pos[3];                         /* output: where the nozzle is, mm */
	float tension[HPH_MAX_LINES];         /* output: what the lines carry at rest, N */
	float fit_rms;                        /* output: how well the samples agree, mm */
	float spread;                         /* output: position error per mm of sample error */
	uint16_t ticks;                       /* output: elapsed ticks */
	uint8_t status, error;
	uint8_t touched;                      /* output: the bed was felt, so Z is exact */

	uint8_t moving, landing, releasing, waypoint, num_samples, quiet;
	uint16_t phase_ticks;
	float dt;                             /* s since the last tick */
	uint8_t laps, stuck;
	float drag;                           /* learned: force per rotor mass and line speed, 1/s */
	float limit;                          /* strongest pull so far allowed, N */
	float start_turns[HPH_MAX_LINES], last_turns[HPH_MAX_LINES];
	float start_length[HPH_MAX_LINES];    /* the unknowns, mm */
	float vel[3], push[3], lift[3];
	float last_force[HPH_MAX_LINES];
	float from[3], from_vel[3], to[3], to_vel[3]; /* the leg being followed */
	float leg_time, leg_done;             /* s, and the part of it behind us */
	float sample_turns[HPH_MAX_SAMPLES][HPH_MAX_LINES];
	float sample_force[HPH_MAX_SAMPLES][HPH_MAX_LINES];
	float sample_pos[HPH_MAX_SAMPLES][3];
	float sample_miss[HPH_MAX_SAMPLES];   /* how badly each sample fits, mm^2 */
	float highest;                        /* where the bed may show up, mm */
	float extra_N;                        /* learned: how much heavier the mover is than cfg says, N */
	float sink;                           /* how hard the nozzle is lowered, N */
};

/* ---- small helpers ---- */

static inline float hph_clamp(float v, float lo, float hi) { return v < lo ? lo : (v > hi ? hi : v); }

/* Solve the symmetric positive definite 3x3 system m x = b, m stored as xx xy xz yy yz zz. */
static bool hph_solve3(const float m[6], const float b[3], float x[3])
{
	const float a = m[3] * m[5] - m[4] * m[4];
	const float c = m[2] * m[4] - m[1] * m[5];
	const float d = m[1] * m[4] - m[2] * m[3];
	const float det = m[0] * a + m[1] * c + m[2] * d;
	if (!(det > 1.0e-9f)) { return false; }
	const float e = m[0] * m[5] - m[2] * m[2];
	const float f = m[1] * m[2] - m[0] * m[4];
	const float g = m[0] * m[3] - m[1] * m[1];
	x[0] = (a * b[0] + c * b[1] + d * b[2]) / det;
	x[1] = (c * b[0] + e * b[1] + f * b[2]) / det;
	x[2] = (d * b[0] + f * b[1] + g * b[2]) / det;
	return true;
}

/* Line lengths at pos, and the directions they grow in. */
static void hph_geometry(const struct hph_config *c, const float pos[3], float length[], float dir[][3])
{
	for (int i = 0; i < c->n; ++i) {
		const float x = pos[0] - c->anchor[i][0], y = pos[1] - c->anchor[i][1], z = pos[2] - c->anchor[i][2];
		const float l = sqrtf(x * x + y * y + z * z), inv = 1.0f / (l > 1.0f ? l : 1.0f);
		length[i] = l;
		dir[i][0] = x * inv; dir[i][1] = y * inv; dir[i][2] = z * inv;
	}
	if (c->lengths) { c->lengths(c->ctx, pos, length); }
}

static void hph_normal(const float dir[][3], unsigned mask, int n, float m[6])
{
	memset(m, 0, 6 * sizeof(float));
	for (int i = 0; i < n; ++i) {
		if (!(mask >> i & 1u)) { continue; }
		m[0] += dir[i][0] * dir[i][0]; m[1] += dir[i][0] * dir[i][1]; m[2] += dir[i][0] * dir[i][2];
		m[3] += dir[i][1] * dir[i][1]; m[4] += dir[i][1] * dir[i][2]; m[5] += dir[i][2] * dir[i][2];
	}
}

/* Move pos to where the lines have the given lengths (least squares, a few Newton steps). If the
 * nozzle is known to touch the bed, z = 0 counts as one more measurement.
 * Leaves in residual[] what no position can explain, and in dir[] the line directions there. */
static bool hph_locate(const struct hph_config *c, const float wanted[], bool on_bed, float pos[3],
                       float residual[], float dir[][3], int iterations)
{
	float length[HPH_MAX_LINES];
	for (int it = 0;; ++it) {
		hph_geometry(c, pos, length, dir);
		float m[6], b[3] = { 0, 0, 0 }, step[3];
		for (int i = 0; i < c->n; ++i) {
			residual[i] = wanted[i] - length[i];
			for (int j = 0; j < 3; ++j) { b[j] += dir[i][j] * residual[i]; }
		}
		if (it == iterations) { return true; }
		hph_normal((const float (*)[3])dir, ~0u, c->n, m);
		if (on_bed) { m[5] += 1.0f; b[2] -= pos[2]; }
		if (!hph_solve3(m, b, step)) { return false; }
		for (int j = 0; j < 3; ++j) { pos[j] += step[j]; }
	}
}

/* Line forces closest to want[] that add up to wrench on the mover and stay within [lo, hi].
 * A line pulls against the direction its length grows in. Every line gets want plus its share of a
 * common push, clamped, and Newton's method finds the push. Lines at a limit do not respond and
 * drop out of the matrix, so a full step can overshoot: it is halved until it improves things. */
static void hph_distribute(const struct hph_config *c, const float dir[][3], const float wrench[3],
                           const float want[], float lo, float hi, float force[])
{
	float y[3] = { 0.0f, 0.0f, 0.0f }, step[3] = { 0.0f, 0.0f, 0.0f }, best = -1.0e30f, scale = 1.0f;
	for (int round = 0; round < 24; ++round) {
		unsigned responds = 0;
		float at[3], lack[3] = { wrench[0], wrench[1], wrench[2] }, m[6];
		for (int j = 0; j < 3; ++j) { at[j] = y[j] + scale * step[j]; }
		float value = at[0] * wrench[0] + at[1] * wrench[1] + at[2] * wrench[2];
		for (int i = 0; i < c->n; ++i) {
			const float push = dir[i][0] * at[0] + dir[i][1] * at[1] + dir[i][2] * at[2];
			const float f = want[i] - push, off = hph_clamp(f, lo, hi) - want[i];
			force[i] = want[i] + off;
			value += 0.5f * off * off + push * force[i];
			if (f > lo && f < hi) { responds |= 1u << i; }
			for (int j = 0; j < 3; ++j) { lack[j] += dir[i][j] * force[i]; }
		}
		if (value < best - 1.0e-5f * fabsf(best) && scale > 0.01f) { scale *= 0.5f; continue; }
		best = value;
		memcpy(y, at, sizeof(y));
		if (lack[0] * lack[0] + lack[1] * lack[1] + lack[2] * lack[2] < 1.0e-4f) { return; }
		hph_normal(dir, responds, c->n, m);
		m[0] += 0.02f; m[3] += 0.02f; m[5] += 0.02f; /* solvable even if few lines respond */
		if (!hph_solve3(m, lack, step)) { return; }
		scale = 1.0f;
	}
}

/* ---- finding the start lengths ---- */

/* Motor turns from the origin to where line i has paid out `mm` more than at the origin: the root
 * of a t + b t^2 = mm that becomes t = mm / a as b goes to 0, written so that nothing cancels when
 * b t is small. A spool asked for more line than it holds (no real root) stops at its last turn,
 * where a + 2 b t = 0. Only a wrong guess of the start lengths gets there. */
static float hph_turns_from_origin(const struct hph_config *c, int i, float mm)
{
	const float a = c->mm_per_turn[i], b = c->mm_per_turn2[i], disc = a * a + 4.0f * b * mm;
	if (disc < 0.0f) { return -0.5f * a / b; }
	return 2.0f * mm / (a + sqrtf(disc));
}

/* Length of line i after the motor made `turns` turns since the start, stretch included. */
static float hph_length(const struct hph_state *h, int i, float turns, float force)
{
	const struct hph_config *c = h->cfg;
	const float start = h->start_length[i];
	/* Payout is a t + b t^2 in turns t from the origin. Expanded around the start, t = before + turns. */
	const float before = hph_turns_from_origin(c, i, start - c->origin_length[i]);
	const float rope = start + turns * (c->mm_per_turn[i] + c->mm_per_turn2[i] * (turns + 2.0f * before));
	return rope + force * (c->stretch0[i] + c->stretch1[i] * rope);
}

/* b := inv(l) b for a lower triangular l */
static void hph_forward_substitute(const float l[][HPH_MAX_LINES], int n, float b[])
{
	for (int i = 0; i < n; ++i) {
		for (int k = 0; k < i; ++k) { b[i] -= l[i][k] * b[k]; }
		b[i] /= l[i][i];
	}
}

/* Fit the start lengths to every sample. Each sample's position is eliminated: what remains is one
 * symmetric n x n system however many samples there are. */
static bool hph_fit(struct hph_state *h, int iterations)
{
	const struct hph_config *c = h->cfg;
	const int n = c->n;
	bool done = false;
	for (int it = 0; it < iterations && !done; ++it) {
		float a[HPH_MAX_LINES][HPH_MAX_LINES] = { { 0 } }, b[HPH_MAX_LINES] = { 0 }, sum = 0.0f;
		for (int k = 0; k < h->num_samples; ++k) {
			float want[HPH_MAX_LINES], r[HPH_MAX_LINES], dir[HPH_MAX_LINES][3], m[6], w[3];
			float left[3] = { 0.0f, 0.0f, 0.0f }, step[3];
			for (int i = 0; i < n; ++i) { want[i] = hph_length(h, i, h->sample_turns[k][i], h->sample_force[k][i]); }
			const bool on_bed = h->touched && k == h->num_samples - 1;
			if (!hph_locate(c, want, on_bed, h->sample_pos[k], r, dir, 2)) { return false; }
			hph_normal((const float (*)[3])dir, ~0u, n, m);
			for (int i = 0; i < n; ++i) {
				for (int j = 0; j < 3; ++j) { left[j] += dir[i][j] * r[i]; }
			}
			if (on_bed) { m[5] += 1.0f; left[2] -= h->sample_pos[k][2]; }
			if (!hph_solve3(m, left, step)) { return false; }
			h->sample_miss[k] = on_bed ? h->sample_pos[k][2] * h->sample_pos[k][2] : 0.0f;
			for (int i = 0; i < n; ++i) {
				if (!hph_solve3(m, dir[i], w)) { return false; }
				h->sample_miss[k] += r[i] * r[i];
				for (int j = 0; j < n; ++j) {
					const float p = (i == j ? 1.0f : 0.0f) - (w[0] * dir[j][0] + w[1] * dir[j][1] + w[2] * dir[j][2]);
					a[i][j] += p;
				}
				/* What a last step of the position would still explain does not count. */
				b[i] += r[i] - (dir[i][0] * step[0] + dir[i][1] * step[1] + dir[i][2] * step[2]);
			}
			sum += h->sample_miss[k];
		}
		h->fit_rms = sqrtf(sum / (float)(h->num_samples * (n - 3) + h->touched));
		/* A whiff of damping keeps the directions no sample has told us about yet where they are. */
		for (int i = 0; i < n; ++i) { a[i][i] += 1.0e-5f; }
		/* Cholesky, in place. */
		for (int i = 0; i < n; ++i) {
			for (int j = 0; j <= i; ++j) {
				float s = a[i][j];
				for (int k = 0; k < j; ++k) { s -= a[i][k] * a[j][k]; }
				if (i == j) {
					if (!(s > 1.0e-7f)) { s = 1.0e-7f; }
					a[i][i] = sqrtf(s);
				} else {
					a[i][j] = s / a[j][j];
				}
			}
		}
		hph_forward_substitute((const float (*)[HPH_MAX_LINES])a, n, b);
		float biggest = 0.0f;
		for (int i = n - 1; i >= 0; --i) {
			for (int k = i + 1; k < n; ++k) { b[i] -= a[k][i] * b[k]; }
			b[i] /= a[i][i];
			h->start_length[i] -= b[i];
			if (fabsf(b[i]) > biggest) { biggest = fabsf(b[i]); }
		}
		done = biggest < 0.002f || it == iterations - 1;
		if (done) {
			/* Poses that lie too close together agree with almost anything. The same matrix tells
			 * how much an error in the samples is magnified in the position at the last one. */
			float length[HPH_MAX_LINES], dir[HPH_MAX_LINES][3], m[6], sum2 = 0.0f, g[3][HPH_MAX_LINES], w[3];
			hph_geometry(c, h->sample_pos[h->num_samples - 1], length, dir);
			hph_normal((const float (*)[3])dir, ~0u, n, m);
			if (h->touched) { m[5] += 1.0f; }
			for (int i = 0; i < n; ++i) {
				if (!hph_solve3(m, dir[i], w)) { return false; }
				for (int j = 0; j < 3; ++j) { g[j][i] = w[j]; }
			}
			for (int j = 0; j < 3; ++j) {
				hph_forward_substitute((const float (*)[HPH_MAX_LINES])a, n, g[j]);
				for (int i = 0; i < n; ++i) { sum2 += g[j][i] * g[j][i]; }
			}
			h->spread = sqrtf(sum2);
		}
	}
	return true;
}

/* ---- the sequence ---- */

#define HPH_SPEED 600.0f                  /* mm/s along the route */
#define HPH_ACCEL 4000.0f                 /* mm/s^2 */
#define HPH_OMEGA 14.0f                   /* stiffness of the steering, rad/s */
#define HPH_MAX_RMS 0.4f                  /* if samples agree better than this, all of them are fine, mm */
#define HPH_MAX_ERROR 6.0f                /* expected position error before landing: any more would be unsafe, mm */
#define HPH_WINDING_SPEED 300.0f          /* slack faster than this is not hurried any more, mm/s */
#define HPH_TOO_FAR 6.0f                  /* no line should move this far, in units of cfg->reach */
#define HPH_LANDING_Z 12.0f               /* the route ends this far above the origin, mm ... */
#define HPH_LANDING_SPEED 50.0f           /* ... and from there it goes down gently, mm/s */
#define HPH_NEAR_BED 4.0f                 /* a stop higher than this is only believed after a firm push, mm */
#define HPH_DOUBT 6.0f                    /* the bed may show up this many times the expected error too high */
#define HPH_NO_BED 20.0f                  /* going down this far below Z 0 means there is no bed, mm */

/* Where to go after the first lift, in units of cfg->reach. The poses must not share a plane, nor
 * lie symmetrically around the origin, or some combination of start lengths would not show. */
static const float hph_route[][3] = {
	{ 0.87f, 0.5f, 0.45f }, { -0.87f, 0.5f, 0.9f }, { 0.0f, -1.0f, 0.45f }, { 0.0f, 0.0f, 0.0f }
};
enum { HPH_LAST = (int)(sizeof(hph_route) / sizeof(hph_route[0])) };

static enum hph_status hph_fail(struct hph_state *h, enum hph_error why)
{
	h->error = (uint8_t)why;
	h->status = HPH_FAILED;
	return HPH_FAILED;
}

static float hph_norm(const float a[3]) { return sqrtf(a[0] * a[0] + a[1] * a[1] + a[2] * a[2]); }

static float hph_distance(const float a[3], const float b[3])
{
	const float d[3] = { a[0] - b[0], a[1] - b[1], a[2] - b[2] };
	return hph_norm(d);
}

/* Waypoint 0 is a lift straight up, because the nozzle may be resting on the bed. */
static void hph_waypoint(const struct hph_state *h, int k, float out[3])
{
	if (k == 0) { memcpy(out, h->lift, sizeof(h->lift)); return; }
	for (int j = 0; j < 3; ++j) { out[j] = hph_route[k - 1][j] * h->cfg->reach; }
	if (k == HPH_LAST) { out[2] = HPH_LANDING_Z; }
}

/* Point, velocity and acceleration on the leg, a cubic from (from, from_vel) to (to, to_vel). */
static void hph_reference(const struct hph_state *h, float pos[3], float vel[3], float acc[3])
{
	const float T = h->leg_time, s = h->leg_done, s2 = s * s, s3 = s2 * s;
	for (int j = 0; j < 3; ++j) {
		const float d = h->to[j] - h->from[j], a = h->from_vel[j] * T, b = h->to_vel[j] * T;
		pos[j] = h->from[j] + d * (3.0f * s2 - 2.0f * s3) + a * (s - 2.0f * s2 + s3) + b * (s3 - s2);
		vel[j] = (d * 6.0f * (s - s2) + a * (1.0f - 4.0f * s + 3.0f * s2) + b * (3.0f * s2 - 2.0f * s)) / T;
		acc[j] = (d * (6.0f - 12.0f * s) + a * (6.0f * s - 4.0f) + b * (6.0f * s - 2.0f)) / (T * T);
	}
}

/* Plan the leg from the given point and velocity to the current waypoint, passing it in the
 * direction of the line between its neighbours. */
static void hph_go(struct hph_state *h, const float pos[3], const float vel[3])
{
	hph_waypoint(h, h->waypoint, h->to);
	memcpy(h->from, pos, sizeof(h->from));
	memcpy(h->from_vel, vel, sizeof(h->from_vel));
	memset(h->to_vel, 0, sizeof(h->to_vel));
	if (h->waypoint < HPH_LAST) {
		float before[3] = { h->lift[0], h->lift[1], 0.0f }, after[3];
		if (h->waypoint > 0) { hph_waypoint(h, h->waypoint - 1, before); }
		hph_waypoint(h, h->waypoint + 1, after);
		const float time = (hph_distance(before, h->to) + hph_distance(h->to, after)) / HPH_SPEED;
		for (int j = 0; j < 3; ++j) { h->to_vel[j] = (after[j] - before[j]) / time; }
	}
	/* Long enough for the distance, and for the change of velocity. */
	const float d = hph_distance(pos, h->to);
	const float by_speed = 1.2f * d / HPH_SPEED, by_accel = sqrtf(6.0f * d / HPH_ACCEL);
	const float by_turn = 2.0f * hph_distance(vel, h->to_vel) / HPH_ACCEL;
	h->leg_time = 0.1f;
	if (h->leg_time < by_speed) { h->leg_time = by_speed; }
	if (h->leg_time < by_turn) { h->leg_time = by_turn; }
	if (h->waypoint == HPH_LAST && h->leg_time < by_accel) { h->leg_time = by_accel; }
	h->leg_done = 0.0f;
}

static void hph_forget(struct hph_state *h, int k)
{
	const size_t after = (size_t)(--h->num_samples - k);
	memmove(h->sample_turns[k], h->sample_turns[k + 1], after * sizeof(h->sample_turns[0]));
	memmove(h->sample_force[k], h->sample_force[k + 1], after * sizeof(h->sample_force[0]));
	memmove(h->sample_pos[k], h->sample_pos[k + 1], after * sizeof(h->sample_pos[0]));
}

/* The sample to give up when there is no room left: the one closest to its two neighbours. */
static int hph_least_useful(const struct hph_state *h)
{
	int least = 0;
	float shortest = 1.0e30f;
	for (int i = 0; i < h->num_samples; ++i) {
		float near1 = 1.0e30f, near2 = 1.0e30f;
		for (int j = 0; j < h->num_samples; ++j) {
			const float d = hph_distance(h->sample_pos[i], h->sample_pos[j]);
			if (j == i || d >= near2) { continue; }
			if (d < near1) { near2 = near1; near1 = d; } else { near2 = d; }
		}
		if (near1 + near2 < shortest) { shortest = near1 + near2; least = i; }
	}
	return least;
}

/* Remember this pose and refit. A line that went slack for a moment spoils a sample. Once there are
 * more samples than unknowns, one that fits much worse than the others is thrown out. If all fit
 * equally badly, the machine is just not quite like its configuration, and every sample helps to
 * average that out. Returns false if the readings make no sense at all. */
static bool hph_sample(struct hph_state *h, const float rel[])
{
	const struct hph_config *c = h->cfg;
	const size_t size = (size_t)c->n * sizeof(float);
	float want[HPH_MAX_LINES], res[HPH_MAX_LINES], dir[HPH_MAX_LINES][3];
	if (h->num_samples == HPH_MAX_SAMPLES) { hph_forget(h, hph_least_useful(h)); }
	memcpy(h->sample_turns[h->num_samples], rel, size);
	memcpy(h->sample_force[h->num_samples], h->tension, size);
	memcpy(h->sample_pos[h->num_samples], h->pos, sizeof(h->pos));
	h->num_samples++;
	for (;;) {
		if (!hph_fit(h, 8)) { return false; }
		if (h->num_samples * (c->n - 3) <= c->n || h->fit_rms < HPH_MAX_RMS) { break; }
		int worst = 0;
		float sum = 0.0f;
		for (int i = 0; i < h->num_samples; ++i) {
			sum += h->sample_miss[i];
			if (h->touched && i == h->num_samples - 1) { continue; } /* the one on the bed is worth more than all others */
			if (h->sample_miss[i] > h->sample_miss[worst]) { worst = i; }
		}
		const float others = (sum - h->sample_miss[worst]) / (float)(h->num_samples - 1);
		if (h->num_samples < 3 || h->sample_miss[worst] < 6.0f * others) { break; }
		hph_forget(h, worst);
	}
	for (int i = 0; i < c->n; ++i) { want[i] = hph_length(h, i, rel[i], h->tension[i]); }
	return hph_locate(c, want, h->touched, h->pos, res, dir, 4);
}

/* How far off the position probably is, mm */
static float hph_expected_error(const struct hph_state *h)
{
	return h->spread * (h->fit_rms > 0.05f ? h->fit_rms : 0.05f);
}

/* Do the samples pin the position down well enough? */
static bool hph_sure(const struct hph_state *h)
{
	return h->num_samples * (h->cfg->n - 3) >= h->cfg->n + 2 && hph_expected_error(h) < HPH_MAX_ERROR;
}

/* False for infinity and NaN too */
static bool hph_within(float v, float lo, float hi) { return v >= lo && v <= hi; }

/* Are these numbers that a machine can have, with lines that hold the nozzle from all sides? */
static bool hph_config_ok(const struct hph_config *c)
{
	const float small = 1.0e-6f, big = 1.0e6f, middle[3] = { 0.0f, 0.0f, 0.5f * c->reach };
	float length[HPH_MAX_LINES], dir[HPH_MAX_LINES][3], m[6], out[3];
	if (c->n < 4 || c->n > HPH_MAX_LINES || !hph_within(c->weight_N, small, big) || !hph_within(c->reach, 1.0f, big)
	    || !hph_within(c->min_force, small, big) || !hph_within(c->max_force, c->min_force * 1.01f, big)) { return false; }
	for (int i = 0; i < c->n; ++i) {
		for (int j = 0; j < 3; ++j) { if (!hph_within(c->anchor[i][j], -big, big)) { return false; } }
		if (!hph_within(c->origin_length[i], 1.0f, big) || !hph_within(c->mm_per_turn[i], small, big)
		    || !hph_within(c->mm_per_turn2[i], -big, big) || !hph_within(c->stretch0[i], 0.0f, big)
		    || !hph_within(c->stretch1[i], -small, big) || !hph_within(c->rotor_kg[i], small * small, big)
		    || !hph_within(c->hold_force[i], 0.0f, big)) { return false; }
	}
	hph_geometry(c, middle, length, dir);
	hph_normal((const float (*)[3])dir, ~0u, c->n, m);
	for (int i = 0; i < c->n; ++i) { if (!hph_within(length[i], 1.0f, big)) { return false; } }
	return hph_solve3(m, middle, out) && hph_norm(out) < 1.0e3f * hph_norm(middle);
}

static void hph_start(struct hph_state *h, const struct hph_config *c)
{
	memset(h, 0, sizeof(*h));
	h->cfg = c;
	h->limit = 4.0f * c->min_force + 2.0f * c->weight_N;
	if (!hph_config_ok(c)) { hph_fail(h, HPH_BAD_CONFIG); }
}

/* Wind in the slack. The forces balance around a point above the origin, so a mover that already
 * hangs drifts there, and one that rests on the bed just gets lighter. */
static enum hph_status hph_tighten(struct hph_state *h, const float turns[])
{
	const struct hph_config *c = h->cfg;
	const float target[3] = { 0.0f, 0.0f, 0.5f * c->reach }, weight[3] = { 0.0f, 0.0f, c->weight_N };
	float dir[HPH_MAX_LINES][3], length[HPH_MAX_LINES], full[HPH_MAX_LINES];
	hph_geometry(c, target, length, dir);
	hph_distribute(c, (const float (*)[3])dir, weight, c->hold_force, c->min_force, c->max_force, full);
	const float ramp = hph_clamp((float)h->phase_ticks * (HPH_TICK_S / 0.2f), 0.1f, 1.0f);
	bool winding = ramp < 1.0f, pulled = false;
	for (int i = 0; i < c->n; ++i) {
		if (h->ticks == 1) { h->start_turns[i] = h->last_turns[i] = turns[i]; }
		const float v = (turns[i] - h->last_turns[i]) * c->mm_per_turn[i] / h->dt;
		if (fabsf(v) > 150.0f) { winding = true; }
		const float moved = (turns[i] - h->start_turns[i]) * c->mm_per_turn[i];
		if (moved < -HPH_TOO_FAR * c->reach) { return hph_fail(h, HPH_STUCK_SLACK); }
		if (moved > 40.0f) { pulled = true; }
		/* A loose line has nothing but the rotor to hold it back: do not let it whip. */
		h->force[i] = ramp * full[i] * hph_clamp(1.0f - (-v - HPH_WINDING_SPEED) / HPH_WINDING_SPEED, 0.1f, 1.0f);
		h->last_turns[i] = turns[i];
	}
	h->quiet = winding ? 0 : (uint8_t)(h->quiet + 1);
	/* A slack line only winds in. One that pays out is pulled by a nozzle that is on its way
	 * somewhere, because cfg->weight_N is off: take control. */
	if (h->quiet >= 5 || (pulled && ramp >= 1.0f)) {
		/* First guess, wrong by up to a few hundred mm: on the bed at the origin. If the nozzle
		 * hangs higher than that, everything until the first good fit happens higher up. */
		hph_geometry(c, h->pos, length, dir);
		for (int i = 0; i < c->n; ++i) {
			h->start_turns[i] = turns[i];
			h->start_length[i] = length[i] - h->force[i] * (c->stretch0[i] + c->stretch1[i] * length[i]);
		}
		memcpy(h->sample_force[0], h->force, sizeof(h->force));
		memcpy(h->tension, h->force, sizeof(h->force));
		h->num_samples = 1;
		h->moving = 1;
		h->lift[2] = 0.35f * c->reach;
		hph_go(h, h->pos, h->vel);
		h->phase_ticks = 0;
	} else if ((float)h->phase_ticks > 5.0f / HPH_TICK_S) {
		return hph_fail(h, HPH_STUCK_SLACK);
	}
	return HPH_RUNNING;
}

/* The nozzle stands on the bed, or below where the bed would be, and has been sampled there. Let the
 * lines go from pushing it down to what they will carry later on. How much they stretch is only
 * known to 10 % or so, so the final tension is right only if there is hardly any left to change. */
static enum hph_status hph_release(struct hph_state *h, const float rel[], const float dir[][3])
{
	const struct hph_config *c = h->cfg;
	const int ramp = 4, rest = 3;
	if (h->releasing <= ramp) {
		const float press = 0.2f * c->min_force, wrench[3] = { 0.0f, 0.0f, c->weight_N + h->extra_N - press };
		float goal[HPH_MAX_LINES];
		hph_distribute(c, dir, wrench, c->hold_force, c->min_force, c->max_force, goal);
		for (int i = 0; i < c->n; ++i) {
			h->force[i] += (goal[i] - h->force[i]) / (float)(ramp + 1 - h->releasing);
		}
	} else if (h->releasing > ramp + rest) {
		float want[HPH_MAX_LINES], res[HPH_MAX_LINES], at[HPH_MAX_LINES][3];
		memcpy(h->tension, h->force, sizeof(h->force));
		for (int i = 0; i < c->n; ++i) { want[i] = hph_length(h, i, rel[i], h->tension[i]); }
		if (!hph_locate(c, want, h->touched, h->pos, res, at, 4)) { return hph_fail(h, HPH_NO_FIT); }
		h->status = HPH_DONE;
	}
	h->releasing++;
	return (enum hph_status)h->status;
}

static enum hph_status hph_step(struct hph_state *h, const float turns[])
{
	const struct hph_config *c = h->cfg;
	const int n = c->n;
	h->phase_ticks++;
	if (!h->moving) { return hph_tighten(h, turns); }

	/* Where are we, given the start lengths found so far? */
	float rel[HPH_MAX_LINES], want[HPH_MAX_LINES], res[HPH_MAX_LINES], dir[HPH_MAX_LINES][3];
	float before[3], ref[3], ref_vel[3], ref_acc[3], wrench[3] = { 0.0f, 0.0f, c->weight_N };
	memcpy(before, h->pos, sizeof(before));
	for (int i = 0; i < n; ++i) {
		rel[i] = turns[i] - h->start_turns[i];
		if (fabsf(rel[i] * c->mm_per_turn[i]) > HPH_TOO_FAR * c->reach) { return hph_fail(h, HPH_RUNAWAY); }
		want[i] = hph_length(h, i, rel[i], h->tension[i]);
	}
	if (!hph_locate(c, want, false, h->pos, res, dir, 2)) { return hph_fail(h, HPH_NO_FIT); }
	for (int j = 0; j < 3; ++j) { h->vel[j] += 0.7f * ((h->pos[j] - before[j]) / h->dt - h->vel[j]); }

	if (h->releasing) { return hph_release(h, rel, (const float (*)[3])dir); }

	/* Sample along the way, but not while the forces jump. A better fit moves the whole picture, so
	 * the route is replanned from where the nozzle turned out to be. */
	const bool last = h->waypoint == HPH_LAST;
	float jump = 0.0f;
	for (int i = 0; i < n; ++i) {
		jump += fabsf(h->force[i] - h->last_force[i]);
		h->last_force[i] = h->force[i];
	}
	if (!(last && h->leg_done > 0.7f) && !h->landing && jump < c->min_force
	    && hph_distance(h->pos, h->sample_pos[h->num_samples - 1]) > 0.35f * c->reach) {
		hph_reference(h, ref, ref_vel, ref_acc);
		memcpy(before, h->pos, sizeof(before));
		if (!hph_sample(h, rel)) { return hph_fail(h, HPH_NO_FIT); }
		if (hph_distance(h->pos, before) > 5.0f) {
			for (int j = 0; j < 3; ++j) { ref[j] += h->pos[j] - before[j]; }
			hph_go(h, ref, ref_vel);
		}
	}

	/* Follow the reference with a damped spring. It waits if the nozzle cannot keep up. */
	hph_reference(h, ref, ref_vel, ref_acc);
	const float behind = hph_distance(ref, h->pos);
	const float pace = hph_clamp((60.0f - behind) / 40.0f, 0.0f, 1.0f);
	h->leg_done += pace * h->dt / h->leg_time;
	if (h->leg_done >= 1.0f) {
		h->leg_done = 1.0f;
		hph_reference(h, ref, ref_vel, ref_acc);
		if (last) {
			h->landing = 1;
			h->highest = HPH_NEAR_BED + HPH_DOUBT * hph_expected_error(h);
		} else {
			if (h->waypoint == HPH_LAST - 1 && !hph_sure(h)) {
				/* Not good enough to go near the bed yet: go round once more. */
				if (++h->laps == 3) { return hph_fail(h, HPH_NO_FIT); }
				h->waypoint = 0;
			}
			h->waypoint++;
			hph_go(h, ref, ref_vel);
		}
	}
	hph_reference(h, ref, ref_vel, ref_acc);
	/* Modest forces first. If the nozzle stays stuck, allow more, up to the configured limit. */
	h->stuck = pace > 0.0f ? 0 : (uint8_t)(h->stuck + 1);
	if (h->stuck > 20) { h->limit *= 1.3f; h->stuck = 0; }
	const float limit = h->limit < c->max_force ? h->limit : c->max_force;
	float rotors = 0.0f, along = 0.0f;
	for (int i = 0; i < n; ++i) { rotors += c->rotor_kg[i] * (1.0f / 3.0f); }
	const float mass = c->weight_N * (1.0f / 9.81f) + rotors;
	const float kp = mass * HPH_OMEGA * HPH_OMEGA * 1.0e-3f, kd = 1.8f * mass * HPH_OMEGA * 1.0e-3f;
	/* Hanging low, whichever way it flies, means the mover is heavier than we were told. */
	if (!h->landing && pace >= 1.0f) {
		h->extra_N = hph_clamp(h->extra_N + kp * (ref[2] - h->pos[2]) * (HPH_TICK_S / 0.3f),
		                       -0.9f * c->weight_N, c->weight_N);
	}
	wrench[2] += h->extra_N;
	float carried[3] = { 0.0f, 0.0f, c->weight_N + h->extra_N };
	for (int j = 0; j < 3; ++j) {
		const float lag = ref[j] - h->pos[j], acc = pace * pace * ref_acc[j] * 1.0e-3f;
		along += lag * ref_vel[j];
		/* Standing still short of the goal means friction holds the mover: lean on it. */
		h->push[j] += (h->landing || pace < 1.0f ? 6.0f * kp * lag : -5.0f * h->push[j]) * HPH_TICK_S;
		h->push[j] = hph_clamp(h->push[j], -0.5f * limit, 0.5f * limit);
		carried[j] += c->weight_N * (1.0f / 9.81f) * acc;
		wrench[j] += hph_clamp(mass * acc + kp * lag + kd * (pace * ref_vel[j] - h->vel[j]) + h->push[j], -0.5f * limit, 0.5f * limit);
	}
	if (h->landing) {
		/* Lower the nozzle at a steady speed until it stays put although it is pushed down with
		 * min_force. High above the bed that is friction, or a wrong weight: push harder. */
		const float most = c->min_force + (h->pos[2] > HPH_NEAR_BED ? 0.5f * c->weight_N : 0.0f);
		const float slow = HPH_LANDING_SPEED + h->vel[2];
		const float grow = h->vel[2] > -0.2f * HPH_LANDING_SPEED ? c->min_force * (1.0f / 0.12f) : 2.0f * kp * slow;
		h->sink = hph_clamp(h->sink + grow * HPH_TICK_S, -0.5f * c->weight_N, most);
		wrench[2] = c->weight_N + h->extra_N - h->sink - hph_clamp(kd * slow, -limit, c->min_force);
		h->quiet = (h->sink >= most && fabsf(h->vel[2]) < 5.0f) ? (uint8_t)(h->quiet + 1) : 0;
	}
	/* Lagging behind means more drag than allowed for. Learn it, per rotor: friction acts there. */
	const float speed2 = pace * (ref_vel[0] * ref_vel[0] + ref_vel[1] * ref_vel[1] + ref_vel[2] * ref_vel[2]);
	if (speed2 > 50.0f * 50.0f) {
		h->drag = hph_clamp(h->drag + kp * along / (rotors * 1.0e-3f * speed2) * (HPH_TICK_S / 0.1f), 0.0f, 2000.0f);
	}
	hph_distribute(c, (const float (*)[3])dir, wrench, c->hold_force, c->min_force, limit, h->force);
	/* The rest of the push goes into friction and the rotors. The lines themselves carry this: */
	hph_distribute(c, (const float (*)[3])dir, carried, h->force, 0.0f, c->max_force, h->tension);
	for (int i = 0; i < n; ++i) {
		const float payout = pace * (dir[i][0] * ref_vel[0] + dir[i][1] * ref_vel[1] + dir[i][2] * ref_vel[2]);
		h->force[i] = hph_clamp(h->force[i] - h->drag * c->rotor_kg[i] * payout * 1.0e-3f, 0.6f * c->min_force, limit);
	}

	if (h->landing) {
		const bool no_bed = h->pos[2] < -HPH_NO_BED;
		if (h->quiet >= 2 && h->pos[2] > h->highest) { return hph_fail(h, HPH_OBSTRUCTED); }
		if (h->quiet >= 2 || no_bed) {
			/* Resting on the bed, the lines carry what the motors pull. */
			h->touched = !no_bed;
			if (h->touched) { memcpy(h->tension, h->force, sizeof(h->force)); }
			if (!hph_sample(h, rel)) { return hph_fail(h, HPH_NO_FIT); }
			if (!hph_sure(h)) { return hph_fail(h, HPH_NO_FIT); }
			h->releasing = 1;
		}
	}
	if ((float)h->phase_ticks > 15.0f / HPH_TICK_S) { return hph_fail(h, HPH_NOT_MOVING); }
	return HPH_RUNNING;
}

/* Call this every HPH_TICK_S with how far each motor has turned (positive pays out line, any zero
 * point), then apply h->force[]. `passed` is how many ticks ago the last call was, normally 1. A late
 * tick has flown on for longer with the same forces, but ramps and rests only count forces that were
 * really applied. */
static enum hph_status hph_tick(struct hph_state *h, const float turns[], uint32_t passed)
{
	if (h->status != HPH_RUNNING) { return (enum hph_status)h->status; }
	if (h->ticks == 0) { passed = 1; }
	if (passed > HPH_MAX_LATE) { return hph_fail(h, HPH_TOO_LATE); }
	h->dt = (float)passed * HPH_TICK_S;
	h->ticks = (uint16_t)(h->ticks + passed);
	if (hph_step(h, turns) == HPH_RUNNING) {
		/* Whatever went wrong before this point, it must not reach the motors */
		for (int i = 0; i < h->cfg->n; ++i) {
			if (!hph_within(h->force[i], 0.0f, h->cfg->max_force)) { return hph_fail(h, HPH_NO_FIT); }
		}
	}
	return (enum hph_status)h->status;
}

#endif /* HANGPRINTER_HOMING_H */
