// Cable winch stepper kinematics with flex compensation
//
// Copyright (C) 2018-2019  Kevin O'Connor <kevin@koconnor.net>
// Copyright (C) 2024       Contributors
//
// This file may be distributed under the terms of the GNU GPLv3 license.

#include "hangprinter_homing.h"
#include "line_transforms.h"
#include "drum_transform.h"
#include "axis_prediction.h"
#include <limits.h> // INT_MAX
#include <math.h>   // sqrt, fabs, fmax, fmin
#include <stddef.h> // offsetof
#include <stdlib.h> // malloc
#include <string.h> // memset
#include "compiler.h" // __visible
#include "pyhelper.h" // errorf
#include "itersolve.h" // struct stepper_kinematics
#include "trapq.h" // move_get_coord

#ifndef M_PI
#define M_PI 3.14159265358979323846
#endif

#define WINCH_MAX_ANCHORS 26
#define HP_PHYSICS_MAX_AXES WINCH_MAX_ANCHORS
#include "physics_state.h"
extern int input_shaper_calc_coord(struct stepper_kinematics *sk,
    struct trapq *tq, struct move *m, double move_time, struct coord *out);
// Three force rows, plus three moment rows when attachments are configured
#define HP_EQ_MAX_AXES WINCH_MAX_ANCHORS
#include "equilibrium.h"
#define HP_FORWARD_MAX_AXES WINCH_MAX_ANCHORS
#include "forward_solver.h"
#define EPSILON 1e-9
#define G_ACCEL 9.81
// LAMBDA is Tikhonov regularization weight in both the Tikhonov and the QP solver.
#define LAMBDA 1e-3
// Regularization of the force and moment equations. Balancing moments can
// take tension changes that are large compared to the moment they correct,
// so these equations are held much harder than LAMBDA would.
#define LAMBDA_MOMENTS 1e-5

enum winch_force_algorithm {
    WINCH_FORCE_ALGO_TIKHONOV = 0,
    WINCH_FORCE_ALGO_QP = 1,
};

struct winch_flex {
    struct coord anchors[WINCH_MAX_ANCHORS];
    // Line attachment points on the mover, relative to its centre of mass
    struct coord attachments[WINCH_MAX_ANCHORS];
    // 1 / (RMS attachment distance). Zero means no moment equations.
    double inv_attachment_radius;
    int num_anchors;
    int enabled;
    int anchor_mode;
    int flex_compensation_algorithm;
    double buildup_factor;
    // Rope on a drum of radius R sinks by spool_flattening * T / R under
    // tension T (mm^2/N); strained storage keeps its winding strain.
    double spool_flattening;
    int strained_spool_storage;
    double mover_weight;
    double spring_constant;
    double min_force[WINCH_MAX_ANCHORS];
    double max_force[WINCH_MAX_ANCHORS];
    double guy_wires[WINCH_MAX_ANCHORS];
    double effector_reeving_lengths[WINCH_MAX_ANCHORS];
    int ignore_gravity;
    int ignore_pretension;
    double distances_origin[WINCH_MAX_ANCHORS];
    int mechanical_advantage[WINCH_MAX_ANCHORS];
    int lines_per_axis[WINCH_MAX_ANCHORS];
    hp_drum drum[WINCH_MAX_ANCHORS];
    double inv_steps_per_mm[WINCH_MAX_ANCHORS];
    // Swivel pulley at each anchor: wheel radius (0 is a pinhole) and the unit
    // direction the line travels as it enters. Anchors are then the entry points.
    double pulley_radius[WINCH_MAX_ANCHORS];
    struct coord swivel_axis[WINCH_MAX_ANCHORS];
    // Direction-total tension in each line when the motors were zeroed at the origin (G5)
    double home_tension[WINCH_MAX_ANCHORS];
    // Homing worked home_tension out because none was configured
    int home_tension_found;
    // Direction-total tension at which prewound material on each drum was stored (S6; default 0 N)
    double initial_storage_tension[WINCH_MAX_ANCHORS];
    // L3 series structural compliance per axis in mm/N (frame, anchors, drives; default 0, never enters S4 spool storage)
    double structural_compliance[WINCH_MAX_ANCHORS];
    // Stretch present at the origin because of home_tension
    double home_flex[WINCH_MAX_ANCHORS];
    // Initial spool (1 - rho) at encoder zero (initial_storage_tension / (U * N))
    double omr_init[WINCH_MAX_ANCHORS];
    // History-dependent physics state, homing checkpoint, and immutable flush timeline
    hp_physics_state physics_state;
    hp_physics_state checkpoint_state;
    hp_physics_state timeline_base_state;
    struct stepper_kinematics *shaper_sk;
    double checkpoint_time;
    double timeline_base_time;
    double timeline_horizon;
    int has_timeline_base;
    int has_timeline_horizon;
    double *timeline_times;
    hp_spool_axis_state *timeline_spools;
    int timeline_count;
    int timeline_cap;
    uint32_t physics_generation;
    // Strain storage tuning (G28): axes whose rope below the coils that homing
    // wound has an unknown history. Paying out into it makes the history
    // uncertain again.
    uint32_t tuned_floor;
    // Homing has tuned the strain storage, but G28 has not ended yet
    int tuning_pending;
};

struct winch_stepper {
    struct stepper_kinematics sk;
    struct winch_flex *wf;
    int index;
};

static inline double
hypot3(double dx, double dy, double dz)
{
    return sqrt(dx*dx + dy*dy + dz*dz);
}

static hp_line_geometry
line_geometry(const struct winch_flex *wf, int index)
{
    return (hp_line_geometry) {
        wf->anchors[index].axis, wf->swivel_axis[index].axis, wf->pulley_radius[index]
    };
}

static double
line_length(const struct winch_flex *wf, int i, const struct coord *pos,
            struct coord *exit)
{
    hp_line_geometry line = line_geometry(wf, i);
    return hp_routed_length(&line, pos->axis, exit->axis);
}

static int
build_direction_matrix(struct winch_flex *wf, const struct coord *pos,
                       double *A)
{
    int N = wf->num_anchors;
    int valid = 0;
    for (int j = 0; j < N; ++j) {
        struct coord exit;
        line_length(wf, j, pos, &exit);
        double dx = exit.x - pos->x;
        double dy = exit.y - pos->y;
        double dz = exit.z - pos->z;
        double norm = hypot3(dx, dy, dz);
        if (norm < EPSILON) {
            A[0 * N + j] = 0.;
            A[1 * N + j] = 0.;
            A[2 * N + j] = 0.;
            continue;
        }
        double inv = 1.0 / norm;
        A[0 * N + j] = dx * inv;
        A[1 * N + j] = dy * inv;
        A[2 * N + j] = dz * inv;
        valid++;
    }
    return valid >= 3;
}

static inline int
has_attachments(const struct winch_flex *wf)
{
    return wf->inv_attachment_radius > 0.;
}

// Columns hold the force and the moment about the centre of mass that a unit
// tension applies to the mover. Moments are divided by the RMS attachment
// distance so that all six rows are forces of comparable size.
static int
build_wrench_matrix(struct winch_flex *wf, const struct coord *pos, double *A)
{
    int N = wf->num_anchors;
    if (!build_direction_matrix(wf, pos, A))
        return 0;
    for (int j = 0; j < N; ++j) {
        hp_wrench_moment(A, N, j,
                         wf->attachments[j].x * wf->inv_attachment_radius,
                         wf->attachments[j].y * wf->inv_attachment_radius,
                         wf->attachments[j].z * wf->inv_attachment_radius);
    }
    return 1;
}

static int
compute_static_forces(struct winch_flex *wf, const struct coord *pos,
                      double *forces, int algo)
{
    const int n = wf->num_anchors, moments = has_attachments(wf);
    double matrix[HP_EQ_MAX_ROWS * WINCH_MAX_ANCHORS];
    memset(forces, 0, sizeof(double) * n);
    if (!(moments ? build_wrench_matrix(wf, pos, matrix)
          : build_direction_matrix(wf, pos, matrix)))
        return 0;
    double load[HP_EQ_MAX_ROWS] = {0.};
    if (!wf->ignore_gravity)
        load[2] = wf->mover_weight * G_ACCEL;
    const hp_force_problem problem = {
        moments ? 6 : 3, n, matrix, load,
        moments ? LAMBDA_MOMENTS : LAMBDA, 1e-3, 100
    };
    const hp_force_limits limits = {
        wf->min_force, wf->max_force, wf->ignore_pretension
    };
    hp_force_result result;
    if (algo == WINCH_FORCE_ALGO_QP) {
        hp_box_workspace work;
        result = hp_solve_bounded_tensions(&problem, &limits, &work, forces);
    } else if (algo == WINCH_FORCE_ALGO_TIKHONOV) {
        hp_soft_workspace work;
        result = hp_solve_soft_forces(&problem, &limits,
            HP_FORCE_SIGNED_IF_NEGATIVE_TARGET, 0.75, &work, forces);
    } else {
        return 0;
    }
    if (result == HP_FORCE_INVALID)
        return 0;
    for (int i = n; i < WINCH_MAX_ANCHORS; ++i)
        forces[i] = 0.;
    return 1;
}

static int
has_structural_compliance(const struct winch_flex *wf)
{
    if (!wf)
        return 0;
    for (int i = 0; i < wf->num_anchors; ++i) {
        if (wf->structural_compliance[i] > 0.)
            return 1;
    }
    return 0;
}

static int
has_span_compliance(const struct winch_flex *wf)
{
    return wf && ((wf->spring_constant > 0.) || has_structural_compliance(wf));
}

static int
is_spool_history_tracked(const struct winch_flex *wf)
{
    return wf && (wf->spring_constant > 0.)
        && fabs(wf->buildup_factor) <= 1e-12
        && (wf->spool_flattening > 0. || wf->strained_spool_storage != 0);
}

static int
is_spool_history_compensated(const struct winch_flex *wf)
{
    return is_spool_history_tracked(wf) && wf->enabled;
}

static double
axis_omr(const struct winch_flex *wf, int idx, double tension_n, int is_strand)
{
    if (!is_spool_history_tracked(wf) || idx < 0 || idx >= wf->num_anchors)
        return 0.;
    if (is_strand)
        return hp_spool_one_minus_rho_strand(
            tension_n, wf->drum[idx].radius_mm, wf->spool_flattening,
            wf->strained_spool_storage, wf->spring_constant);
    return hp_spool_axis_omr(
        tension_n, (double)wf->mechanical_advantage[idx],
        (double)wf->lines_per_axis[idx], wf->drum[idx].radius_mm,
        wf->spool_flattening, wf->strained_spool_storage, wf->spring_constant);
}

static hp_span_model
span_model(const struct winch_flex *wf, int i)
{
    return (hp_span_model) {
        wf->mechanical_advantage[i] > 0 ? wf->mechanical_advantage[i] : 1.,
        wf->lines_per_axis[i] > 0 ? wf->lines_per_axis[i] : 1.,
        wf->guy_wires[i], wf->effector_reeving_lengths[i], wf->spring_constant,
        wf->structural_compliance[i], EPSILON
    };
}

static double
line_stretch(const struct winch_flex *wf, int i, double length, double force)
{
    hp_span_model span = span_model(wf, i);
    return hp_span_at_distance(&span, length, force);
}

static double
axis_correction(const struct winch_flex *wf, int axis, double distance,
                double force, const hp_sheave_route *route,
                const hp_spool_axis_state *spool, double *rest, double *omr)
{
    hp_span_model span = span_model(wf, axis);
    hp_winding_model winding = {
        wf->drum[axis].radius_mm, wf->spool_flattening, wf->strained_spool_storage,
        is_spool_history_tracked(wf)
    };
    hp_axis_prediction result;
    int valid = hp_predict_axis(&span, &winding, distance, force,
        wf->distances_origin[axis], wf->home_flex[axis], route, spool, &result);
    if (rest)
        *rest = result.rest_payout_mm;
    if (omr)
        *omr = result.winding_omr;
    // Keep the span correction when the winding preview is unavailable.
    return valid ? result.correction_mm : result.span_correction_mm;
}

static void
evaluate_payout_with_state(struct winch_flex *wf, double x, double y, double z,
                           double *distances, double *flex,
                           const hp_sheave_route *routes,
                           const hp_physics_state *state,
                           double *rest_out, double *omr_out)
{
    int num = wf->num_anchors;
    struct coord pos;
    pos.x = x;
    pos.y = y;
    pos.z = z;
    for (int i = 0; i < num; ++i) {
        struct coord exit;
        distances[i] = line_length(wf, i, &pos, &exit);
    }
    const hp_physics_state *st = state ? state : &wf->physics_state;
    int hist_tracked = is_spool_history_tracked(wf);
    if (!wf->enabled) {
        double forces[WINCH_MAX_ANCHORS];
        if (hist_tracked && omr_out) {
            memset(forces, 0, sizeof(forces));
            compute_static_forces(wf, &pos, forces, wf->flex_compensation_algorithm);
        }
        for (int i = 0; i < num; ++i) {
            flex[i] = 0.;
            if (rest_out)
                rest_out[i] = hp_relative_payout(distances[i], wf->distances_origin[i], 0.);
            if (omr_out) {
                if (hist_tracked) {
                    hp_span_model span = span_model(wf, i);
                    double tension = hp_strand_at_drum(
                        &span, forces[i], routes ? &routes[i] : NULL);
                    omr_out[i] = axis_omr(wf, i, tension, 1);
                } else {
                    omr_out[i] = st->spool[i].omr_init;
                }
            }
        }
        return;
    }
    double forces[WINCH_MAX_ANCHORS];
    memset(forces, 0, sizeof(forces));
    compute_static_forces(wf, &pos, forces, wf->flex_compensation_algorithm);
    int spool_comp = is_spool_history_compensated(wf);
    for (int i = 0; i < num; ++i) {
        // Without a spring constant or structural compliance there is no stretch to compensate
        if (!(wf->spring_constant > 0.) && !(wf->structural_compliance[i] > 0.)) {
            flex[i] = 0.;
            if (rest_out)
                rest_out[i] = hp_relative_payout(distances[i], wf->distances_origin[i], 0.);
            if (omr_out)
                omr_out[i] = st->spool[i].omr_init;
            continue;
        }
        flex[i] = axis_correction(wf, i, distances[i], forces[i],
            routes ? &routes[i] : NULL, spool_comp ? &st->spool[i] : NULL,
            rest_out ? &rest_out[i] : NULL, omr_out ? &omr_out[i] : NULL);
    }
}

static void
evaluate_single_axis_with_spool(struct winch_flex *wf, int axis,
                                double x, double y, double z,
                                const hp_spool_axis_state *spool_axis,
                                double *distance_out, double *flex_out)
{
    struct coord pos;
    pos.x = x;
    pos.y = y;
    pos.z = z;
    struct coord exit;
    double d_axis = line_length(wf, axis, &pos, &exit);
    *distance_out = d_axis;
    if (!wf->enabled || (!(wf->spring_constant > 0.) && !(wf->structural_compliance[axis] > 0.))) {
        *flex_out = 0.;
        return;
    }
    double forces[WINCH_MAX_ANCHORS];
    memset(forces, 0, sizeof(forces));
    compute_static_forces(wf, &pos, forces, wf->flex_compensation_algorithm);
    *flex_out = axis_correction(wf, axis, d_axis, forces[axis], NULL,
        is_spool_history_compensated(wf) ? spool_axis : NULL, NULL, NULL);
}

static void
routed_lengths_and_payout_corrections(struct winch_flex *wf, double x, double y, double z,
                                      double *distances, double *flex)
{
    evaluate_payout_with_state(wf, x, y, z, distances, flex, NULL, &wf->physics_state, NULL, NULL);
}

static int
valid_sheave_state(struct winch_flex *wf, const hp_sheave_route *routes, size_t count)
{
    if (!wf || !routes || count != (size_t)wf->num_anchors || !wf->enabled
        || !(wf->spring_constant > 0.)) return 0;
    for (size_t i = 0; i < count; ++i)
        if (!(wf->lines_per_axis[i] > 0.) || !(wf->mechanical_advantage[i] > 0.)
            || !hp_valid_sheave_route(routes[i], wf->mechanical_advantage[i])) return 0;
    return 1;
}

int __visible
winch_flex_calc_sheave_arrays(struct winch_flex *wf, double x, double y, double z,
                              const hp_sheave_route *routes, size_t count,
                              double *distances, double *flex)
{
    if (!distances || !flex || !isfinite(x) || !isfinite(y) || !isfinite(z)
        || !valid_sheave_state(wf, routes, count)) return 0;
    evaluate_payout_with_state(wf, x, y, z, distances, flex, routes, &wf->physics_state, NULL, NULL);
    for (size_t i = 0; i < count; ++i)
        if (!isfinite(distances[i]) || !isfinite(flex[i])) return 0;
    return 1;
}

int __visible
winch_flex_calc_at_state(struct winch_flex *wf, double x, double y, double z,
                         int use_checkpoint, const hp_sheave_route *routes, size_t count,
                         double *distances, double *flex)
{
    if (!wf || wf->num_anchors <= 0 || !distances || !flex
        || !isfinite(x) || !isfinite(y) || !isfinite(z))
        return 0;
    if ((routes || count) && !valid_sheave_state(wf, routes, count))
        return 0;
    const hp_physics_state *st = use_checkpoint ? &wf->checkpoint_state : &wf->physics_state;
    evaluate_payout_with_state(wf, x, y, z, distances, flex,
                               (routes && count) ? routes : NULL, st, NULL, NULL);
    for (int i = 0; i < wf->num_anchors; ++i)
        if (!isfinite(distances[i]) || !isfinite(flex[i]))
            return 0;
    return 1;
}

static inline double
relative_payout_to_motor_position(struct winch_flex *wf, int idx, double line_pos)
{
    if (!wf || idx < 0 || idx >= wf->num_anchors)
        return line_pos;
    const hp_drum *drum = &wf->drum[idx];
    if (drum->k2 == 0. || wf->inv_steps_per_mm[idx] <= 0.)
        return line_pos;
    // Klipper stepper positions are in mm at the nominal rotation distance.
    return hp_drum_motor(drum, line_pos, HP_DRUM_CLAMP)
        * wf->inv_steps_per_mm[idx];
}

static inline double
motor_position_to_relative_payout(struct winch_flex *wf, int idx, double motor_pos)
{
    if (!wf || idx < 0 || idx >= wf->num_anchors)
        return motor_pos;
    const hp_drum *drum = &wf->drum[idx];
    if (drum->units_per_mm <= 0. || fabs(drum->k0) <= 1e-16)
        return motor_pos;
    return hp_drum_payout(drum, motor_pos * drum->units_per_mm);
}

// ---- Forward transform (motor positions -> Cartesian) ----
struct winch_forward_snapshot {
    struct winch_flex *wf;
    const hp_sheave_route *routes;
    const hp_physics_state *state;
};

static void
forward_corrections(const void *context, const double pos[3], double *out)
{
    const struct winch_forward_snapshot *frozen = context;
    double distances[WINCH_MAX_ANCHORS];
    evaluate_payout_with_state(frozen->wf, pos[0], pos[1], pos[2],
        distances, out, frozen->routes, frozen->state, NULL, NULL);
}

int __visible
winch_forward_solve_at_state(struct winch_flex *wf, const double *motor_pos,
                    const double *initial_guess, double eta, double tol,
                    int halley_iters, int max_iters,
                    double *out_pos, double *out_cost, int *out_iters,
                    const hp_sheave_route *routes, size_t count,
                    int use_checkpoint)
{
    if (!wf || !motor_pos || !out_pos)
        return 0;
    if ((routes || count) && !valid_sheave_state(wf, routes, count)) return 0;
    int N = wf->num_anchors;
    if (N < 3 || N > WINCH_MAX_ANCHORS)
        return 0;
    if (halley_iters < 0)
        halley_iters = 0;
    if (max_iters < 0)
        max_iters = 0;
    hp_line_geometry lines[WINCH_MAX_ANCHORS];
    double payout[WINCH_MAX_ANCHORS];
    for (int i = 0; i < N; ++i) {
        lines[i] = line_geometry(wf, i);
        payout[i] = motor_position_to_relative_payout(wf, i, motor_pos[i]);
    }
    const struct winch_forward_snapshot snapshot = {
        wf, routes, use_checkpoint ? &wf->checkpoint_state : &wf->physics_state
    };
    const hp_forward_problem problem = {
        N, wf->anchor_mode, lines, wf->distances_origin, payout,
        wf->enabled ? forward_corrections : NULL, &snapshot
    };
    const hp_forward_options options = {eta, tol, halley_iters, max_iters, EPSILON};
    const double origin[3] = {0., 0., 0.};
    hp_forward_workspace work;
    hp_forward_result r = hp_forward_solve(&problem, initial_guess ? initial_guess : origin,
                                           &options, &work);
    memcpy(out_pos, r.pos, sizeof(r.pos));
    if (out_cost)
        *out_cost = r.cost;
    if (out_iters)
        *out_iters = r.iterations;
    return r.status == HP_FORWARD_CONVERGED && r.cost <= 10.;
}

int __visible
winch_forward_solve_at_sheave_state(struct winch_flex *wf, const double *motor_pos,
                    const double *initial_guess, double eta, double tol,
                    int halley_iters, int max_iters,
                    double *out_pos, double *out_cost, int *out_iters,
                    const hp_sheave_route *routes, size_t count)
{
    return winch_forward_solve_at_state(wf, motor_pos, initial_guess, eta, tol,
            halley_iters, max_iters, out_pos, out_cost, out_iters, routes, count, 0);
}

int __visible
winch_forward_solve(struct winch_flex *wf, const double *motor_pos,
                    const double *initial_guess, double eta, double tol,
                    int halley_iters, int max_iters,
                    double *out_pos, double *out_cost, int *out_iters)
{
    return winch_forward_solve_at_sheave_state(wf, motor_pos, initial_guess, eta, tol,
            halley_iters, max_iters, out_pos, out_cost, out_iters, NULL, 0);
}

static const hp_spool_axis_state *
lookup_timeline_spool(const struct winch_flex *wf, int axis, double t)
{
    if (!wf || axis < 0 || axis >= wf->num_anchors)
        return NULL;
    if (wf->timeline_count <= 0 || !wf->timeline_times || !wf->timeline_spools)
        return &wf->physics_state.spool[axis];
    if (t < wf->timeline_times[0] && wf->has_timeline_base)
        return &wf->timeline_base_state.spool[axis];
    int lo = 0, hi = wf->timeline_count - 1;
    while (lo < hi) {
        int mid = lo + ((hi - lo + 1) >> 1);
        if (wf->timeline_times[mid] <= t)
            lo = mid;
        else
            hi = mid - 1;
    }
    return &wf->timeline_spools[(size_t)lo * (size_t)wf->num_anchors + (size_t)axis];
}

static double
calc_position_common(struct winch_stepper *ws, struct move *m, double move_time)
{
    struct coord pos = move_get_coord(m, move_time);
    struct winch_flex *wf = ws->wf;
    int i = ws->index;
    const hp_spool_axis_state *sp = (m->node.next != NULL)
        ? lookup_timeline_spool(wf, i, m->print_time + move_time)
        : &wf->physics_state.spool[i];
    double routed_length = 0., correction = 0.;
    evaluate_single_axis_with_spool(wf, i, pos.x, pos.y, pos.z, sp,
                                    &routed_length, &correction);
    double payout = hp_relative_payout(routed_length, wf->distances_origin[i], correction);
    return relative_payout_to_motor_position(wf, i, payout);
}

static double
winch_stepper_calc_position(struct stepper_kinematics *sk, struct move *m,
                            double move_time)
{
    struct winch_stepper *ws = container_of(sk, struct winch_stepper, sk);
    return calc_position_common(ws, m, move_time);
}

struct winch_flex * __visible
winch_flex_alloc(void)
{
    struct winch_flex *wf = malloc(sizeof(*wf));
    if (!wf)
        return NULL;
    memset(wf, 0, sizeof(*wf));
    return wf;
}

void __visible
winch_flex_free(struct winch_flex *wf)
{
    if (!wf)
        return;
    free(wf->timeline_times);
    free(wf->timeline_spools);
    free(wf);
}

static void
compute_omr_init_all(struct winch_flex *wf)
{
    for (int i = 0; i < wf->num_anchors; ++i) {
        double omr0 = axis_omr(wf, i, wf->initial_storage_tension[i], 0);
        wf->omr_init[i] = isfinite(omr0) ? hp_spool_clamp_omr(omr0) : 0.;
    }
}

static int
has_accumulated_physical_history(const struct winch_flex *wf)
{
    if (!wf)
        return 0;
    if (wf->timeline_count > 0 || wf->has_timeline_horizon)
        return 1;
    for (int i = 0; i < wf->num_anchors; ++i) {
        if (wf->physics_state.spool[i].count > 0u
            || fabs(wf->physics_state.spool[i].enc_mm) > 1e-6
            || fabs(wf->physics_state.spool[i].rest_mm) > 1e-6
            || wf->checkpoint_state.spool[i].count > 0u
            || fabs(wf->checkpoint_state.spool[i].enc_mm) > 1e-6
            || fabs(wf->checkpoint_state.spool[i].rest_mm) > 1e-6) {
            return 1;
        }
    }
    return 0;
}

static void
reset_timeline_cache(struct winch_flex *wf)
{
    if (!wf)
        return;
    wf->timeline_base_state = wf->physics_state;
    wf->timeline_base_time = 0.;
    wf->has_timeline_base = 1;
    wf->timeline_count = 0;
    wf->has_timeline_horizon = 0;
    wf->timeline_horizon = 0.;
}

static void
init_home_physics_states(struct winch_flex *wf, int uncertain)
{
    if (!wf || wf->num_anchors <= 0)
        return;
    compute_omr_init_all(wf);
    uint32_t flags = is_spool_history_tracked(wf)
        ? (uint32_t)HP_PHYSICS_FLAG_SPOOL_HISTORY : 0u;
    if (uncertain)
        flags |= (uint32_t)HP_PHYSICS_FLAG_UNCERTAIN;
    ++wf->physics_generation;
    hp_physics_state_init_home(&wf->physics_state, (uint16_t)wf->num_anchors,
                               flags, wf->omr_init, wf->physics_generation);
    wf->tuned_floor = 0u;
    wf->tuning_pending = 0;
    wf->checkpoint_state = wf->physics_state;
    wf->checkpoint_time = 0.;
    reset_timeline_cache(wf);
}

static void
recalc_origin_geometry(struct winch_flex *wf)
{
    int num = wf->num_anchors;
    if (num <= 0)
        return;

    struct coord origin = {0}, exit;
    for (int i = 0; i < num; ++i) {
        wf->distances_origin[i] = line_length(wf, i, &origin, &exit);
        wf->home_flex[i] = line_stretch(wf, i, wf->distances_origin[i],
                                        wf->home_tension[i]);
    }
}

static void
recalc_origin(struct winch_flex *wf)
{
    int num = wf->num_anchors;
    if (num <= 0)
        return;
    recalc_origin_geometry(wf);
    init_home_physics_states(wf, 1);
}

static int
append_timeline_knot(struct winch_flex *wf, double t)
{
    int n = wf->num_anchors;
    if (n <= 0 || !isfinite(t))
        return 0;
    if (wf->timeline_count >= wf->timeline_cap) {
        if (wf->timeline_cap > INT_MAX / 2)
            return 0;
        int new_cap = wf->timeline_cap > 0 ? wf->timeline_cap * 2 : 64;
        if ((size_t)new_cap > SIZE_MAX / ((size_t)n * sizeof(hp_spool_axis_state)))
            return 0;
        double *new_times = realloc(wf->timeline_times, (size_t)new_cap * sizeof(double));
        if (!new_times)
            return 0;
        wf->timeline_times = new_times;
        hp_spool_axis_state *new_spools = realloc(
            wf->timeline_spools, (size_t)new_cap * (size_t)n * sizeof(hp_spool_axis_state));
        if (!new_spools)
            return 0;
        wf->timeline_spools = new_spools;
        wf->timeline_cap = new_cap;
    }
    wf->timeline_times[wf->timeline_count] = t;
    memcpy(&wf->timeline_spools[(size_t)wf->timeline_count * (size_t)n],
           wf->physics_state.spool, (size_t)n * sizeof(hp_spool_axis_state));
    wf->timeline_count++;
    return 1;
}

static int
is_shaper_active(const struct winch_flex *wf)
{
    return wf && wf->shaper_sk
        && (wf->shaper_sk->gen_steps_pre_active > 0.
            || wf->shaper_sk->gen_steps_post_active > 0.);
}

static struct coord
sample_trapq_coord(struct winch_flex *wf, struct trapq *tq, struct move *m,
                   double move_time, int use_shaper)
{
    if (use_shaper && wf && wf->shaper_sk) {
        struct coord out;
        if (input_shaper_calc_coord(wf->shaper_sk, tq, m, move_time, &out))
            return out;
    }
    return move_get_coord(m, move_time);
}

// Would moving axis i to target (encoder mm, or rest mm if by_rest) pay out
// more than the coils that the last strain storage tuning wound? Below them the
// rope's history is unknown. Once the stack is used up, any payout is too much.
// Until G28 ends, the tuning may still let a line out further: the rope that
// it winds in again on the way back is known, and the floor moves with it.
static int
pays_below_tuning(const struct winch_flex *wf, const hp_spool_axis_state *s,
                  int i, double target, int by_rest)
{
    if (wf->tuning_pending || !(wf->tuned_floor >> i & 1u) || !isfinite(target))
        return 0;
    double ahead = target - (by_rest ? s->rest_mm : s->enc_mm);
    if (!(ahead > 0.))
        return 0;
    if (s->count == 0u)
        return 1;
    double known = 0.;
    for (uint16_t k = 0u; k < s->count; ++k)
        known += (double)s->coils[k].geom_mm
            - (by_rest ? (double)s->coils[k].deficit_mm : 0.);
    return ahead > known + 1e-6 * (1. + known);
}


static void
commit_pose_on_state(struct winch_flex *wf, hp_physics_state *st,
                     double x, double y, double z)
{
    if (!wf || !st || !isfinite(x) || !isfinite(y) || !isfinite(z))
        return;
    int n = wf->num_anchors;
    double distances[WINCH_MAX_ANCHORS], flex[WINCH_MAX_ANCHORS];
    double rest[WINCH_MAX_ANCHORS], omr[WINCH_MAX_ANCHORS];
    evaluate_payout_with_state(wf, x, y, z, distances, flex, NULL, st, rest, omr);
    if (!is_spool_history_tracked(wf)) {
        int moved = 0;
        for (int i = 0; i < n; ++i) {
            if (!isfinite(rest[i]))
                continue;
            if (fabs(rest[i] - st->spool[i].rest_mm) > 0.0 || st->spool[i].count > 0u) {
                st->spool[i].count = 0u;
                moved = 1;
            }
            st->spool[i].rest_mm = rest[i];
            st->spool[i].enc_mm = rest[i];
        }
        if (moved)
            hp_physics_state_set_uncertain(st, 1);
        return;
    }
    int comp = is_spool_history_compensated(wf), below = 0;
    for (int i = 0; i < n; ++i) {
        if (!isfinite(rest[i]) || !isfinite(omr[i]))
            continue;
        below |= pays_below_tuning(wf, &st->spool[i], i, rest[i], comp);
        if (comp)
            (void)hp_spool_commit_rest(&st->spool[i], rest[i], omr[i]);
        else
            (void)hp_spool_commit_enc(&st->spool[i], rest[i], omr[i]);
    }
    if (below)
        hp_physics_state_set_uncertain(st, 1);
}

static int
integrate_trapq_segment(struct winch_flex *wf, struct trapq *tq, struct move *m,
                        double t_a, double t_b, int use_shaper)
{
    if (!(t_b > t_a))
        return 1;
    if (wf->timeline_count == 0 && !wf->has_timeline_horizon) {
        wf->timeline_base_state = wf->physics_state;
        wf->timeline_base_time = t_a;
        wf->has_timeline_base = 1;
        if (!append_timeline_knot(wf, t_a))
            return 0;
    }
    struct coord p0 = sample_trapq_coord(wf, tq, m, t_a - m->print_time, use_shaper);
    struct coord p1 = sample_trapq_coord(wf, tq, m, t_b - m->print_time, use_shaper);
    double dist = hypot3(p1.x - p0.x, p1.y - p0.y, p1.z - p0.z);
    double step_len = use_shaper ? 2.0 : 5.0;
    double raw_steps = dist > 0. ? ceil(dist / step_len) : 1.;
    if (use_shaper) {
        double time_steps = ceil((t_b - t_a) / 0.002);
        if (time_steps > raw_steps)
            raw_steps = time_steps;
    }
    if (!isfinite(raw_steps) || raw_steps > 4096.)
        raw_steps = 4096.;
    int steps = (int)raw_steps;
    if (steps < 1)
        steps = 1;
    double dt = (t_b - t_a) / (double)steps;
    for (int k = 1; k <= steps; ++k) {
        double tk = (k == steps) ? t_b : (t_a + dt * (double)k);
        struct coord pk = sample_trapq_coord(wf, tq, m, tk - m->print_time, use_shaper);
        commit_pose_on_state(wf, &wf->physics_state, pk.x, pk.y, pk.z);
        if (!append_timeline_knot(wf, tk))
            return 0;
    }
    return 1;
}

void __visible
winch_flex_prepare_flush(struct winch_flex *wf, struct trapq *tq,
                         double step_gen_time, double clear_history_time)
{
    if (!wf || !tq || wf->num_anchors <= 0 || !isfinite(step_gen_time))
        return;
    int n = wf->num_anchors;
    trapq_check_sentinels(tq);

    double clean_clear = isfinite(clear_history_time) ? clear_history_time : 0.0;
    double prune_before = fmin(clean_clear, step_gen_time - 1.0);
    if (wf->timeline_count > 64 && wf->timeline_times && wf->timeline_spools) {
        int keep_from = 0;
        while (keep_from + 1 < wf->timeline_count && wf->timeline_times[keep_from] < prune_before)
            ++keep_from;
        if (keep_from >= 64) {
            int base_idx = keep_from - 1;
            memcpy(wf->timeline_base_state.spool,
                   &wf->timeline_spools[(size_t)base_idx * (size_t)n],
                   (size_t)n * sizeof(hp_spool_axis_state));
            wf->timeline_base_time = wf->timeline_times[base_idx];
            wf->has_timeline_base = 1;
            int rem = wf->timeline_count - keep_from;
            memmove(wf->timeline_times, wf->timeline_times + keep_from,
                    (size_t)rem * sizeof(double));
            memmove(wf->timeline_spools,
                    &wf->timeline_spools[(size_t)keep_from * (size_t)n],
                    (size_t)rem * (size_t)n * sizeof(hp_spool_axis_state));
            wf->timeline_count = rem;
        }
    }

    int use_shaper = is_shaper_active(wf);
    double pre = use_shaper ? wf->shaper_sk->gen_steps_pre_active : 0.;
    double post = use_shaper ? wf->shaper_sk->gen_steps_post_active : 0.;

    struct move *head_sentinel = list_first_entry(&tq->moves, struct move, node);
    struct move *tail_sentinel = list_last_entry(&tq->moves, struct move, node);
    for (struct move *m = list_next_entry(head_sentinel, node);
         m != tail_sentinel; m = list_next_entry(m, node)) {
        if (m->print_time >= step_gen_time)
            break;
        double move_end = m->print_time + m->move_t;
        double t_a = wf->has_timeline_horizon
            ? fmax(m->print_time, wf->timeline_horizon)
            : m->print_time;
        double t_b = fmin(move_end, step_gen_time);
        if (t_b <= t_a)
            continue;
        if (wf->timeline_count == 0 && !wf->has_timeline_horizon) {
            wf->timeline_base_state = wf->physics_state;
            wf->timeline_base_time = t_a;
            wf->has_timeline_base = 1;
            if (!append_timeline_knot(wf, t_a))
                return;
        }
        if (m->start_v != 0. || m->half_accel != 0.) {
            if (!integrate_trapq_segment(wf, tq, m, t_a, t_b, use_shaper))
                return;
        } else if (use_shaper) {
            double left_end = t_a;
            for (struct move *p = list_prev_entry(m, node);
                 p != head_sentinel && p->print_time + p->move_t + post > t_a;
                 p = list_prev_entry(p, node)) {
                if (p->start_v != 0. || p->half_accel != 0.) {
                    double e = fmin(t_b, p->print_time + p->move_t + post);
                    if (e > left_end)
                        left_end = e;
                }
            }
            double right_start = t_b;
            for (struct move *nx = list_next_entry(m, node);
                 nx != tail_sentinel && nx->print_time - pre < t_b;
                 nx = list_next_entry(nx, node)) {
                if (nx->start_v != 0. || nx->half_accel != 0.) {
                    double s = fmax(t_a, nx->print_time - pre);
                    if (s < right_start)
                        right_start = s;
                }
            }
            if (left_end >= right_start) {
                if (!integrate_trapq_segment(wf, tq, m, t_a, t_b, 1))
                    return;
            } else {
                if (left_end > t_a && !integrate_trapq_segment(wf, tq, m, t_a, left_end, 1))
                    return;
                if (right_start < t_b && !integrate_trapq_segment(wf, tq, m, right_start, t_b, 1))
                    return;
            }
        }
        if (!wf->has_timeline_horizon || t_b > wf->timeline_horizon) {
            wf->timeline_horizon = t_b;
            wf->has_timeline_horizon = 1;
        }
    }

    if (use_shaper && post > 0. && list_prev_entry(tail_sentinel, node) != head_sentinel) {
        double tail_active_end = -INFINITY;
        for (struct move *p = list_prev_entry(tail_sentinel, node);
             p != head_sentinel && p->print_time + p->move_t + post > tail_sentinel->print_time;
             p = list_prev_entry(p, node)) {
            if (p->start_v != 0. || p->half_accel != 0.) {
                double e = p->print_time + p->move_t + post;
                if (e > tail_active_end)
                    tail_active_end = e;
            }
        }
        if (isfinite(tail_active_end)) {
            double tail_a = wf->has_timeline_horizon
                ? fmax(tail_sentinel->print_time, wf->timeline_horizon)
                : tail_sentinel->print_time;
            double tail_b = fmin(tail_active_end, step_gen_time);
            if (tail_b > tail_a) {
                if (!integrate_trapq_segment(wf, tq, tail_sentinel, tail_a, tail_b, 1))
                    return;
                if (!wf->has_timeline_horizon || tail_b > wf->timeline_horizon) {
                    wf->timeline_horizon = tail_b;
                    wf->has_timeline_horizon = 1;
                }
            }
        }
    }
}

void __visible
winch_flex_reset_physics_state(struct winch_flex *wf)
{
    init_home_physics_states(wf, 0);
}

void __visible
winch_flex_save_checkpoint(struct winch_flex *wf, double print_time)
{
    if (!wf)
        return;
    wf->checkpoint_state = wf->physics_state;
    wf->checkpoint_time = print_time;
}

void __visible
winch_flex_set_shaper(struct winch_flex *wf, struct stepper_kinematics *shaper_sk)
{
    if (!wf)
        return;
    wf->shaper_sk = shaper_sk;
}

void __visible
winch_flex_set_uncertain(struct winch_flex *wf, int uncertain)
{
    if (!wf)
        return;
    hp_physics_state_set_uncertain(&wf->physics_state, uncertain ? 1 : 0);
}

int __visible
winch_flex_is_uncertain(const struct winch_flex *wf)
{
    if (!wf)
        return 0;
    return (wf->physics_state.active_flags & (uint32_t)HP_PHYSICS_FLAG_UNCERTAIN) ? 1 : 0;
}

int __visible
winch_flex_is_spool_tracked(const struct winch_flex *wf)
{
    return is_spool_history_tracked(wf);
}

void __visible
winch_flex_commit_pose(struct winch_flex *wf, double x, double y, double z)
{
    if (!wf || wf->num_anchors <= 0 || !isfinite(x) || !isfinite(y) || !isfinite(z))
        return;
    commit_pose_on_state(wf, &wf->physics_state, x, y, z);
    reset_timeline_cache(wf);
}

void __visible
winch_flex_rebase_pose(struct winch_flex *wf, double x, double y, double z)
{
    if (!wf || wf->num_anchors <= 0 || !isfinite(x) || !isfinite(y) || !isfinite(z))
        return;
    double distances[WINCH_MAX_ANCHORS], flex[WINCH_MAX_ANCHORS];
    double rest[WINCH_MAX_ANCHORS];
    evaluate_payout_with_state(wf, x, y, z, distances, flex, NULL,
                               &wf->physics_state, rest, NULL);
    if (wf->enabled && has_span_compliance(wf))
        (void)hp_physics_state_rebase_rest(&wf->physics_state, rest);
    else
        (void)hp_physics_state_rebase_enc(&wf->physics_state, rest);
    reset_timeline_cache(wf);
}

void __visible
winch_flex_reconcile_pose(struct winch_flex *wf, double x, double y, double z,
                          int from_checkpoint)
{
    if (!wf || wf->num_anchors <= 0 || !isfinite(x) || !isfinite(y) || !isfinite(z))
        return;
    int was_uncertain =
        (wf->physics_state.active_flags & (uint32_t)HP_PHYSICS_FLAG_UNCERTAIN) ? 1 : 0;
    hp_physics_state next = from_checkpoint ? wf->checkpoint_state : wf->physics_state;
    commit_pose_on_state(wf, &next, x, y, z);
    if (was_uncertain)
        hp_physics_state_set_uncertain(&next, 1);
    wf->physics_state = next;
    reset_timeline_cache(wf);
}

void __visible
winch_flex_reconcile_motor_positions(struct winch_flex *wf, const double *motor_pos,
                                     double x, double y, double z,
                                     int from_checkpoint)
{
    if (!wf || !motor_pos || wf->num_anchors <= 0
        || !isfinite(x) || !isfinite(y) || !isfinite(z))
        return;
    int n = wf->num_anchors;
    int was_uncertain =
        (wf->physics_state.active_flags & (uint32_t)HP_PHYSICS_FLAG_UNCERTAIN) ? 1 : 0;
    hp_physics_state next = from_checkpoint ? wf->checkpoint_state : wf->physics_state;
    double distances[WINCH_MAX_ANCHORS], flex[WINCH_MAX_ANCHORS];
    double rest[WINCH_MAX_ANCHORS], omr[WINCH_MAX_ANCHORS];
    evaluate_payout_with_state(wf, x, y, z, distances, flex, NULL, &next, rest, omr);
    int tracked = is_spool_history_tracked(wf);
    int all_valid = 1;
    for (int i = 0; i < n; ++i) {
        double enc_mm = motor_position_to_relative_payout(wf, i, motor_pos[i]);
        if (!isfinite(enc_mm)) {
            all_valid = 0;
            continue;
        }
        if (tracked) {
            if (isfinite(omr[i])) {
                if (pays_below_tuning(wf, &next.spool[i], i, enc_mm, 0))
                    hp_physics_state_set_uncertain(&next, 1);
                (void)hp_spool_commit_enc(&next.spool[i], enc_mm, omr[i]);
            } else {
                all_valid = 0;
            }
        } else {
            if (fabs(enc_mm - next.spool[i].rest_mm) > 0.0 || next.spool[i].count > 0u) {
                next.spool[i].count = 0u;
                hp_physics_state_set_uncertain(&next, 1);
            }
            next.spool[i].enc_mm = enc_mm;
            next.spool[i].rest_mm = enc_mm;
        }
    }
    /* Never clear pre-existing uncertainty on checkpoint/endpoint reconciliation; only mark on missing data. */
    if (was_uncertain || !all_valid)
        hp_physics_state_set_uncertain(&next, 1);
    wf->physics_state = next;
    reset_timeline_cache(wf);
}

static void
integrate_interval_range(struct winch_flex *wf, struct trapq *tq,
                         double t_start, double t_end, int use_shaper)
{
    if (!wf || !tq || !(t_end > t_start))
        return;
    trapq_check_sentinels(tq);
    struct move *head_sentinel = list_first_entry(&tq->moves, struct move, node);
    struct move *tail_sentinel = list_last_entry(&tq->moves, struct move, node);
    double cursor = t_start;
    for (struct move *m = list_next_entry(head_sentinel, node);
         m != tail_sentinel; m = list_next_entry(m, node)) {
        double move_end = m->print_time + m->move_t;
        if (move_end <= cursor)
            continue;
        if (m->print_time >= t_end)
            break;
        double a = fmax(cursor, m->print_time);
        double b = fmin(t_end, move_end);
        if (b > a) {
            if (use_shaper || m->start_v != 0. || m->half_accel != 0.)
                (void)integrate_trapq_segment(wf, tq, m, a, b, use_shaper);
            cursor = b;
        }
    }
    if (cursor < t_end && use_shaper) {
        double a = fmax(cursor, tail_sentinel->print_time);
        if (t_end > a && list_prev_entry(tail_sentinel, node) != head_sentinel)
            (void)integrate_trapq_segment(wf, tq, tail_sentinel, a, t_end, 1);
    }
}

void __visible
winch_flex_discard_after_ex(struct winch_flex *wf, struct trapq *tq,
                            double print_time, int mark_uncertain)
{
    if (!wf || wf->num_anchors <= 0 || !isfinite(print_time))
        return;
    int n = wf->num_anchors;
    int did_truncate = 0;
    int was_uncertain = (wf->physics_state.active_flags & (uint32_t)HP_PHYSICS_FLAG_UNCERTAIN) ? 1 : 0;
    double base_t = wf->timeline_base_time;
    if (wf->timeline_count > 0 && wf->timeline_times && wf->timeline_spools) {
        int keep = 0;
        while (keep < wf->timeline_count && wf->timeline_times[keep] <= print_time)
            ++keep;
        did_truncate = (keep < wf->timeline_count)
            || (wf->has_timeline_horizon && print_time + 1e-12 < wf->timeline_horizon);
        if (keep > 0) {
            memcpy(wf->physics_state.spool,
                   &wf->timeline_spools[(size_t)(keep - 1) * (size_t)n],
                   (size_t)n * sizeof(hp_spool_axis_state));
            base_t = wf->timeline_times[keep - 1];
            wf->timeline_horizon = base_t;
            wf->has_timeline_horizon = 1;
        } else if (wf->has_timeline_base) {
            wf->physics_state = wf->timeline_base_state;
            base_t = wf->timeline_base_time;
            wf->has_timeline_horizon = 0;
            wf->timeline_horizon = 0.;
        }
        wf->timeline_count = keep;
    } else if (wf->has_timeline_horizon && print_time + 1e-12 < wf->timeline_horizon
               && wf->has_timeline_base) {
        did_truncate = 1;
        wf->physics_state = wf->timeline_base_state;
        base_t = wf->timeline_base_time;
        wf->has_timeline_horizon = 0;
        wf->timeline_horizon = 0.;
    }
    if (did_truncate) {
        if (wf->has_timeline_base && print_time + 1e-9 < wf->timeline_base_time) {
            hp_physics_state_set_uncertain(&wf->physics_state, 1);
        } else if (print_time > base_t + 1e-9) {
            if (tq != NULL) {
                integrate_interval_range(wf, tq, base_t, print_time, is_shaper_active(wf));
                wf->timeline_horizon = print_time;
                wf->has_timeline_horizon = 1;
            } else {
                hp_physics_state_set_uncertain(&wf->physics_state, 1);
            }
        }
    }
    if (was_uncertain || mark_uncertain)
        hp_physics_state_set_uncertain(&wf->physics_state, 1);
    hp_physics_state_set_spool_active(
        &wf->physics_state, is_spool_history_tracked(wf) ? 1 : 0);
}

void __visible
winch_flex_discard_after(struct winch_flex *wf, double print_time)
{
    winch_flex_discard_after_ex(wf, NULL, print_time, 0);
}

void __visible
winch_flex_get_spool_summary(const struct winch_flex *wf, int axis,
                             int use_checkpoint,
                             double *enc_out, double *rest_out, int *count_out)
{
    if (enc_out)
        *enc_out = 0.;
    if (rest_out)
        *rest_out = 0.;
    if (count_out)
        *count_out = 0;
    if (!wf || axis < 0 || axis >= wf->num_anchors)
        return;
    const hp_physics_state *st = use_checkpoint ? &wf->checkpoint_state : &wf->physics_state;
    const hp_spool_axis_state *s = &st->spool[axis];
    if (enc_out)
        *enc_out = s->enc_mm;
    if (rest_out)
        *rest_out = s->rest_mm;
    if (count_out)
        *count_out = (int)s->count;
}

void __visible
winch_flex_set_swivels(struct winch_flex *wf, const double *radii,
                       const double *axes, const double *home_tension)
{
    if (!wf)
        return;
    for (int i = 0; i < wf->num_anchors; ++i) {
        double ax = axes[i * 3], ay = axes[i * 3 + 1], az = axes[i * 3 + 2];
        double n = hypot3(ax, ay, az);
        wf->pulley_radius[i] = radii[i];
        wf->swivel_axis[i].x = n > 0. ? ax / n : 0.;
        wf->swivel_axis[i].y = n > 0. ? ay / n : 0.;
        wf->swivel_axis[i].z = n > 0. ? az / n : 0.;
        wf->home_tension[i] = home_tension[i];
    }
    /* G5 home_tension / swivels change home_flex & origin geometry only; never wipe or invalidate S5/S6 storage. */
    recalc_origin_geometry(wf);
}

int __visible
winch_flex_set_initial_storage_tension(struct winch_flex *wf,
                                       const double *initial_storage_tension)
{
    if (!wf)
        return 0;
    if (wf->num_anchors <= 0)
        return 1;
    int changed = 0;
    for (int i = 0; i < wf->num_anchors; ++i) {
        double val = initial_storage_tension ? initial_storage_tension[i] : 0.;
        if (!isfinite(val) || val < 0.)
            return 0;
        if (val != wf->initial_storage_tension[i])
            changed = 1;
    }
    if (!changed)
        return 1;
    for (int i = 0; i < wf->num_anchors; ++i)
        wf->initial_storage_tension[i] = initial_storage_tension ? initial_storage_tension[i] : 0.;
    compute_omr_init_all(wf);
    int mark_uncertain = is_spool_history_tracked(wf) && has_accumulated_physical_history(wf);
    for (int i = 0; i < wf->num_anchors; ++i) {
        double omr0 = wf->omr_init[i];
        double rho0 = 1.0 - omr0;
        wf->physics_state.spool[i].omr_init = omr0;
        wf->physics_state.spool[i].rho_init = rho0;
        wf->checkpoint_state.spool[i].omr_init = omr0;
        wf->checkpoint_state.spool[i].rho_init = rho0;
        if (wf->has_timeline_base) {
            wf->timeline_base_state.spool[i].omr_init = omr0;
            wf->timeline_base_state.spool[i].rho_init = rho0;
        }
    }
    if (wf->timeline_spools && wf->timeline_count > 0) {
        size_t n = (size_t)wf->num_anchors;
        for (int k = 0; k < wf->timeline_count; ++k) {
            for (int i = 0; i < wf->num_anchors; ++i) {
                hp_spool_axis_state *sp = &wf->timeline_spools[(size_t)k * n + (size_t)i];
                sp->omr_init = wf->omr_init[i];
                sp->rho_init = 1.0 - wf->omr_init[i];
            }
        }
    }
    if (mark_uncertain) {
        hp_physics_state_set_uncertain(&wf->physics_state, 1);
        hp_physics_state_set_uncertain(&wf->checkpoint_state, 1);
        if (wf->has_timeline_base)
            hp_physics_state_set_uncertain(&wf->timeline_base_state, 1);
    }
    return 1;
}

// Span settings affect the home stretch. Preserve all executed and
// queued winding history, including its initial density and uncertainty.
static int
set_span_values(struct winch_flex *wf, double *destination, const double *values)
{
    for (int i = 0; i < wf->num_anchors; ++i) {
        if (values && (!isfinite(values[i]) || values[i] < 0.))
            return 0;
    }
    for (int i = 0; i < wf->num_anchors; ++i)
        destination[i] = values ? values[i] : 0.;
    recalc_origin_geometry(wf);
    return 1;
}

int __visible
winch_flex_set_structural_compliance(struct winch_flex *wf,
                                     const double *structural_compliance)
{
    return wf && set_span_values(wf, wf->structural_compliance, structural_compliance);
}

int __visible
winch_flex_set_effector_reeving_lengths(struct winch_flex *wf,
                                        const double *lengths)
{
    return wf && set_span_values(wf, wf->effector_reeving_lengths, lengths);
}

static void
set_default_spool_params(struct winch_flex *wf, int idx)
{
    wf->drum[idx] = (hp_drum){ .units_per_mm = 1. };
    wf->inv_steps_per_mm[idx] = 1.;
}

void __visible
winch_flex_set_spool_params(struct winch_flex *wf, int index,
                            double rotation_distance,
                            double steps_per_rotation)
{
    if (!wf || index < 0 || index >= wf->num_anchors)
        return;
    double ma = wf->mechanical_advantage[index];
    if (ma <= 0.)
        ma = 1.;
    double steps_per_mm = rotation_distance > 0.
        ? steps_per_rotation / rotation_distance : 0.;
    wf->inv_steps_per_mm[index] = steps_per_mm > 0. ? 1. / steps_per_mm : 0.;

    const double two_pi = 2.0 * M_PI;
    double r0 = rotation_distance > 0. ? (rotation_distance * ma) / two_pi : 0.;
    hp_drum *drum = &wf->drum[index];
    if (steps_per_mm > 0. && r0 > 0.) {
        // One wound line per drum. Retain the exact stepper scale used by
        // the MCU rather than rounding it through the nominal radius twice.
        *drum = hp_drum_model(r0, steps_per_mm * r0, ma, 1.,
                              wf->buildup_factor, 1e-12);
        drum->units_per_mm = steps_per_mm;
    } else {
        *drum = (hp_drum){ .radius_mm = r0 };
    }
    double omr0 = axis_omr(wf, index, wf->initial_storage_tension[index], 0);
    wf->omr_init[index] = isfinite(omr0) ? hp_spool_clamp_omr(omr0) : 0.;
    wf->physics_state.spool[index].omr_init = wf->omr_init[index];
    wf->physics_state.spool[index].rho_init = 1.0 - wf->omr_init[index];
    wf->checkpoint_state.spool[index].omr_init = wf->omr_init[index];
    wf->checkpoint_state.spool[index].rho_init = 1.0 - wf->omr_init[index];
    if (wf->has_timeline_base) {
        wf->timeline_base_state.spool[index].omr_init = wf->omr_init[index];
        wf->timeline_base_state.spool[index].rho_init = 1.0 - wf->omr_init[index];
    }
    int active = is_spool_history_tracked(wf) ? 1 : 0;
    if (wf->timeline_count == 0
        && !(wf->physics_state.active_flags & (uint32_t)HP_PHYSICS_FLAG_UNCERTAIN)
        && wf->physics_state.spool[index].count == 0u
        && wf->physics_state.spool[index].enc_mm == 0.
        && wf->physics_state.spool[index].rest_mm == 0.) {
        hp_spool_axis_init(&wf->physics_state.spool[index], wf->omr_init[index], active);
    }
    if (wf->timeline_count == 0
        && !(wf->checkpoint_state.active_flags & (uint32_t)HP_PHYSICS_FLAG_UNCERTAIN)
        && wf->checkpoint_state.spool[index].count == 0u
        && wf->checkpoint_state.spool[index].enc_mm == 0.
        && wf->checkpoint_state.spool[index].rest_mm == 0.) {
        hp_spool_axis_init(&wf->checkpoint_state.spool[index], wf->omr_init[index], active);
    }
    if (wf->timeline_count == 0
        && wf->has_timeline_base
        && !(wf->timeline_base_state.active_flags & (uint32_t)HP_PHYSICS_FLAG_UNCERTAIN)
        && wf->timeline_base_state.spool[index].count == 0u
        && wf->timeline_base_state.spool[index].enc_mm == 0.
        && wf->timeline_base_state.spool[index].rest_mm == 0.) {
        hp_spool_axis_init(&wf->timeline_base_state.spool[index], wf->omr_init[index], active);
    }
}

void __visible
winch_flex_configure(struct winch_flex *wf,
                     int num_anchors,
                     const double *anchors,
                     const double *attachments,
                     double buildup_factor,
                     double mover_weight,
                     double spring_constant,
                     const double *min_force,
                     const double *max_force,
                     const double *guy_wires,
                     int flex_compensation_algorithm,
                     int ignore_gravity,
                     int ignore_pretension,
                     const int *mechanical_advantage,
                     const int *lines_per_axis,
                     double spool_flattening,
                     int strained_spool_storage)
{
    if (!wf)
        return;
    if (num_anchors < 0)
        num_anchors = 0;
    if (num_anchors > WINCH_MAX_ANCHORS)
        num_anchors = WINCH_MAX_ANCHORS;
    free(wf->timeline_times);
    free(wf->timeline_spools);
    wf->timeline_times = NULL;
    wf->timeline_spools = NULL;
    wf->timeline_cap = 0;
    wf->timeline_count = 0;
    wf->timeline_base_time = 0.;
    wf->has_timeline_horizon = 0;
    wf->timeline_horizon = 0.;
    wf->num_anchors = num_anchors;
    wf->buildup_factor = buildup_factor;
    wf->spool_flattening = spool_flattening;
    wf->strained_spool_storage = strained_spool_storage;
    wf->mover_weight = mover_weight;
    wf->spring_constant = spring_constant;
    wf->flex_compensation_algorithm = flex_compensation_algorithm;
    wf->ignore_gravity = ignore_gravity;
    wf->ignore_pretension = ignore_pretension;

    for (int i = 0; i < num_anchors; ++i) {
        wf->anchors[i].x = anchors[i * 3];
        wf->anchors[i].y = anchors[i * 3 + 1];
        wf->anchors[i].z = anchors[i * 3 + 2];
        wf->attachments[i].x = attachments[i * 3];
        wf->attachments[i].y = attachments[i * 3 + 1];
        wf->attachments[i].z = attachments[i * 3 + 2];
        wf->min_force[i] = min_force ? min_force[i] : 0.;
        wf->max_force[i] = max_force ? max_force[i] : 120.0;

        if (guy_wires)
            wf->guy_wires[i] = guy_wires[i];
        else
            wf->guy_wires[i] = 0.;

        if (mechanical_advantage)
          wf->mechanical_advantage[i] = mechanical_advantage[i];
        else
          wf->mechanical_advantage[i] = 1;
        wf->lines_per_axis[i] = lines_per_axis ? lines_per_axis[i] : 1;
        wf->initial_storage_tension[i] = 0.;
        wf->structural_compliance[i] = 0.;
        wf->effector_reeving_lengths[i] = 0.;
        set_default_spool_params(wf, i);
    }
    for (int i = num_anchors; i < WINCH_MAX_ANCHORS; ++i) {
        wf->anchors[i].x = wf->anchors[i].y = wf->anchors[i].z = 0.;
        wf->attachments[i].x = wf->attachments[i].y = 0.;
        wf->attachments[i].z = 0.;
        wf->min_force[i] = 0.;
        wf->max_force[i] = 120.0;
        wf->guy_wires[i] = 0.;
        wf->mechanical_advantage[i] = 1;
        wf->lines_per_axis[i] = 1;
        wf->home_tension[i] = 0.;
        wf->initial_storage_tension[i] = 0.;
        wf->structural_compliance[i] = 0.;
        wf->effector_reeving_lengths[i] = 0.;
        set_default_spool_params(wf, i);
    }
    if (wf->flex_compensation_algorithm < WINCH_FORCE_ALGO_TIKHONOV
        || wf->flex_compensation_algorithm > WINCH_FORCE_ALGO_QP) {
        wf->flex_compensation_algorithm = WINCH_FORCE_ALGO_QP;
    }
    double radius_sq = 0.;
    for (int i = 0; i < num_anchors; ++i)
        radius_sq += wf->attachments[i].x * wf->attachments[i].x
            + wf->attachments[i].y * wf->attachments[i].y
            + wf->attachments[i].z * wf->attachments[i].z;
    wf->inv_attachment_radius = radius_sq > EPSILON
        ? sqrt(num_anchors / radius_sq) : 0.;
    recalc_origin(wf);
}

void __visible
winch_flex_calc_arrays(struct winch_flex *wf, double x, double y, double z,
                       double *distances_out, double *flex_out)
{
    if (!wf || wf->num_anchors <= 0)
        return;
    routed_lengths_and_payout_corrections(wf, x, y, z, distances_out, flex_out);
}

int __visible
winch_flex_set_anchor_mode(struct winch_flex *wf, int mode)
{
    if (!wf || mode<0 || mode>3 || (mode==HP_ANCHORS_CUBE_CORNER && wf->num_anchors!=8)) return 0;
    wf->anchor_mode=mode;
    return 1;
}

int __visible
winch_flex_is_reachable(struct winch_flex *wf, double x, double y, double z)
{
    if (!wf) return 0;
    double anchors[WINCH_MAX_ANCHORS][3], position[3]={x,y,z};
    for (int i=0;i<wf->num_anchors;++i) {
        anchors[i][0]=wf->anchors[i].x; anchors[i][1]=wf->anchors[i].y; anchors[i][2]=wf->anchors[i].z;
    }
    return hp_reachable(anchors,wf->num_anchors,wf->anchor_mode,position);
}

void __visible
winch_flex_set_enabled(struct winch_flex *wf, int enabled)
{
    if (!wf)
        return;
    wf->enabled = enabled ? 1 : 0;
    int tracked = is_spool_history_tracked(wf) ? 1 : 0;
    hp_physics_state_set_spool_active(&wf->physics_state, tracked);
    hp_physics_state_set_spool_active(&wf->checkpoint_state, tracked);
    if (wf->has_timeline_base)
        hp_physics_state_set_spool_active(&wf->timeline_base_state, tracked);
    if (wf->timeline_spools && wf->timeline_count > 0 && wf->num_anchors > 0) {
        size_t total = (size_t)wf->timeline_count * (size_t)wf->num_anchors;
        for (size_t k = 0u; k < total; ++k) {
            if (tracked)
                wf->timeline_spools[k].flags |= (uint16_t)HP_SPOOL_FLAG_ACTIVE;
            else
                wf->timeline_spools[k].flags &= (uint16_t)~HP_SPOOL_FLAG_ACTIVE;
        }
    }
}

double __visible
winch_flex_motor_to_line_pos(struct winch_flex *wf, int index,
                             double motor_pos)
{
    if (!wf || index < 0 || index >= wf->num_anchors)
        return motor_pos;
    return motor_position_to_relative_payout(wf, index, motor_pos);
}

struct stepper_kinematics * __visible
winch_stepper_alloc(struct winch_flex *wf, int index)
{
    if (!wf || index < 0 || index >= wf->num_anchors)
        return NULL;
    struct winch_stepper *ws = malloc(sizeof(*ws));
    if (!ws)
        return NULL;
    memset(ws, 0, sizeof(*ws));
    ws->wf = wf;
    ws->index = index;
    ws->sk.calc_position_cb = winch_stepper_calc_position;
    ws->sk.active_flags = AF_X | AF_Y | AF_Z;
    return &ws->sk;
}

// ---- Homing with torque mode and encoders (see hangprinter_homing.h) ----

struct winch_homing {
    struct winch_flex *wf;
    struct hph_config config;
    struct hph_state state;
    // Strain storage tuning: with spool history compensation on, homing winds
    // every line at a known pull. It records that in the spool history, and
    // the search counts the rope that comes off a drum at its real rest length.
    int tuning;
    double mm_per_turn[HPH_MAX_LINES];  // effector mm per motor turn
    double start_turns[HPH_MAX_LINES];
};

static void
homing_lengths(const void *ctx, const float pos[3], float length[])
{
    const struct winch_flex *wf = ctx;
    struct coord p = {.x = pos[0], .y = pos[1], .z = pos[2]}, exit;
    for (int i = 0; i < wf->num_anchors; ++i)
        length[i] = line_length(wf, i, &p, &exit);
}

void __visible
winch_homing_free(struct winch_homing *h)
{
    free(h);
}

// turn_distance[] is how far one motor turn moves each stepper, in mm.
// Returns NULL if this machine cannot be homed this way.
struct winch_homing * __visible
winch_homing_alloc(struct winch_flex *wf, const double *turn_distance)
{
    if (!wf || !turn_distance || wf->num_anchors < 4
        || wf->num_anchors > HPH_MAX_LINES)
        return NULL;
    struct winch_homing *h = calloc(1, sizeof(*h));
    if (!h)
        return NULL;
    h->wf = wf;
    struct hph_config *c = &h->config;
    c->n = wf->num_anchors;
    c->weight_N = wf->mover_weight * 9.81;
    c->lengths = homing_lengths;
    c->ctx = wf;
    double hold[WINCH_MAX_ANCHORS], nearest = 1.e9;
    struct coord above = {.z = HPH_LANDING_Z};
    compute_static_forces(wf, &above, hold, wf->flex_compensation_algorithm);
    c->min_force = wf->min_force[0];
    c->max_force = wf->max_force[0];
    for (int i = 0; i < c->n; ++i) {
        const struct coord *a = &wf->anchors[i];
        c->anchor[i][0] = a->x;
        c->anchor[i][1] = a->y;
        c->anchor[i][2] = a->z;
        c->origin_length[i] = wf->distances_origin[i];
        double out = motor_position_to_relative_payout(wf, i, turn_distance[i]);
        double in = motor_position_to_relative_payout(wf, i, -turn_distance[i]);
        h->mm_per_turn[i] = .5 * (out - in);
        c->mm_per_turn[i] = .5 * (out - in);
        c->mm_per_turn2[i] = .5 * (out + in);
        c->stretch0[i] = line_stretch(wf, i, 0., 1.);
        c->stretch1[i] = (line_stretch(wf, i, 1000., 1.) - c->stretch0[i]) * .001;
        // The motor and spool seen from the line. A ballpark figure is enough,
        // it only tells how briskly to steer.
        const double rotor_inertia = 5.e-5; // kg m^2
        double lever = c->mm_per_turn[i] * .001 / (2. * M_PI);
        c->rotor_kg[i] = lever != 0. ? rotor_inertia / (lever * lever) : 0.;
        c->hold_force[i] = hold[i];
        c->min_force = fmaxf(c->min_force, wf->min_force[i]);
        c->max_force = fminf(c->max_force, wf->max_force[i]);
        double away = sqrt(a->x * a->x + a->y * a->y);
        if (away > 1.)
            nearest = fmin(nearest, away);
    }
    c->reach = .125 * nearest;
    hph_start(&h->state, c);
    // Spool history compensation needs the stored strain known. The lines are
    // about to be wound anew: start a history that homing fills in, and that
    // stays uncertain until G28 has ended well.
    h->tuning = is_spool_history_compensated(wf) && h->state.status == HPH_RUNNING;
    if (h->tuning) {
        init_home_physics_states(wf, 1);
        // Rope that homing did not wind itself was most likely wound by an
        // earlier session, at about the pull that holds the nozzle near the
        // origin. Count it so while searching: that keeps the samples
        // consistent with the rope homing winds, whatever tension it was.
        for (int i = 0; i < c->n; ++i) {
            double omr = axis_omr(wf, i, hold[i], 0);
            if (isfinite(omr)) {
                wf->physics_state.spool[i].omr_init = omr;
                wf->physics_state.spool[i].rho_init = 1. - omr;
            }
        }
    }
    return h;
}

// The rope each drum took in or let out since the last tick, at the pull the
// motor was told to keep up during it. Returns the motor turns that the search
// should see: the rope's rest length, in turns of fresh rope.
static void
homing_record(struct winch_homing *h, const double *turns, float *rest_turns)
{
    struct winch_flex *wf = h->wf;
    for (int i = 0; i < h->config.n; ++i) {
        if (h->state.ticks == 0)
            h->start_turns[i] = turns[i];
        hp_spool_axis_state *sp = &wf->physics_state.spool[i];
        double enc = (turns[i] - h->start_turns[i]) * h->mm_per_turn[i];
        double omr = axis_omr(wf, i, h->state.force[i], 0);
        if (isfinite(omr))
            (void)hp_spool_commit_enc(sp, enc, omr);
        rest_turns[i] = h->start_turns[i] + sp->rest_mm / h->mm_per_turn[i];
    }
}

double __visible
winch_homing_tick_time(void)
{
    return HPH_TICK_S;
}

// One control step. turns[] is how far each motor has turned, positive pays out
// line. Fills in motor torques in Nm with the same sign. Returns hph_status.
int __visible
winch_homing_tick(struct winch_homing *h, const double *turns, int passed
                  , double *torque)
{
    float t[HPH_MAX_LINES] = {0};
    if (h->tuning) {
        homing_record(h, turns, t);
    } else {
        for (int i = 0; i < h->config.n; ++i)
            t[i] = turns[i];
    }
    int status = hph_tick(&h->state, t, passed);
    for (int i = 0; i < h->config.n; ++i)
        torque[i] = -h->state.force[i] * h->config.mm_per_turn[i] * .001 / (2. * M_PI);
    return status;
}

int __visible
winch_homing_error(const struct winch_homing *h)
{
    return h->state.error;
}

// The nozzle has been found, and its position is about to be declared. Fills in
// the position, how sure it is, and how much further each motor must turn before
// its line is stretched the way the declared position implies: like the flex
// model says, or with flex off like winch_home_tension. Without a configured home
// tension that is the lowest tension that holds the nozzle still at the origin.
void __visible
winch_homing_finish(struct winch_homing *h, double *pos, double *expected_error,
                    double *extra_turns)
{
    struct winch_flex *wf = h->wf;
    int n = wf->num_anchors, tension_set = 0;
    for (int i = 0; i < n; ++i)
        tension_set |= wf->home_tension[i] > 0. && !wf->home_tension_found;
    if (!tension_set) {
        struct coord origin = {.x = 0.};
        compute_static_forces(wf, &origin, wf->home_tension,
                              wf->flex_compensation_algorithm);
        wf->home_tension_found = 1;
        recalc_origin_geometry(wf);
    }
    // Some line was wound anew. Without tuning, how tight is not known.
    if (is_spool_history_tracked(wf) && !h->tuning)
        winch_flex_set_uncertain(wf, 1);

    for (int j = 0; j < 3; ++j)
        pos[j] = h->state.pos[j];
    *expected_error = hph_expected_error(&h->state);
    struct coord found = {.x = pos[0], .y = pos[1], .z = pos[2]}, exit;
    double forces[WINCH_MAX_ANCHORS];
    compute_static_forces(wf, &found, forces, wf->flex_compensation_algorithm);
    for (int i = 0; i < n; ++i) {
        double length = line_length(wf, i, &found, &exit);
        double wanted = wf->enabled ? line_stretch(wf, i, length, forces[i])
                                    : wf->home_flex[i];
        double actual = line_stretch(wf, i, length, h->state.tension[i]);
        if (!h->tuning) {
            extra_turns[i] = (actual - wanted) / h->config.mm_per_turn[i];
            continue;
        }
        // Let out that much more rest length, wound at the tension it has now
        hp_spool_axis_state *sp = &wf->physics_state.spool[i];
        double omr = axis_omr(wf, i, h->state.tension[i], 0);
        double enc = hp_spool_preview_enc(sp, sp->rest_mm + actual - wanted, omr);
        if (!isfinite(enc) || !isfinite(omr)) {
            extra_turns[i] = (actual - wanted) / h->config.mm_per_turn[i];
            h->tuning = 0;
            continue;
        }
        extra_turns[i] = (enc - sp->enc_mm) / h->mm_per_turn[i];
        (void)hp_spool_commit_enc(sp, enc, omr);
    }
    for (int i = 0; h->tuning && i < n; ++i) {
        // Below the coils that homing wound, the rope is what it was
        wf->physics_state.spool[i].omr_init = wf->omr_init[i];
        wf->physics_state.spool[i].rho_init = 1. - wf->omr_init[i];
    }
    if (h->tuning) {
        // Known from here on, unless G28 fails or rope of unknown history pays
        // out: below the coils that homing wound, that is what is left.
        for (int i = 0; i < n; ++i)
            wf->tuned_floor |= 1u << i;
        hp_physics_state_set_uncertain(&wf->physics_state, 0);
        wf->tuning_pending = 1;
    }
    wf->checkpoint_state = wf->physics_state;
    reset_timeline_cache(wf);
}

int __visible
winch_flex_is_tuning(const struct winch_flex *wf)
{
    return wf && wf->tuning_pending;
}

// G28 has ended. If it failed after the strain storage was tuned, the motors
// may have moved without the history knowing.
void __visible
winch_flex_end_tuning(struct winch_flex *wf, int success)
{
    if (!wf)
        return;
    if (!success && wf->tuning_pending)
        hp_physics_state_set_uncertain(&wf->physics_state, 1);
    wf->tuning_pending = 0;
}
