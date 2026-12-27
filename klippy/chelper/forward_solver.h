#pragma once

#include <stddef.h>
#include "line_geometry.h"
#include "forward_workspace.h"

#ifndef HP_FORWARD_MAX_AXES
#define HP_FORWARD_MAX_AXES 8
#endif

// The adapter can supply the same correction used for inverse kinematics.
// It writes one value in mm per direction, with the home extension included.
// Every evaluation in a solve must preview the same frozen physical state.
// A null callback selects rigid lines. The solver never advances the state.
typedef void (*hp_forward_corrections)(const void *context, const hp_line_scalar pos[3],
                                       hp_line_scalar *corrections_mm);

typedef struct hp_forward_problem {
    size_t axes;
    int anchor_mode;
    const hp_line_geometry *lines;
    const hp_line_scalar *home_mm;
    const hp_line_scalar *payout_mm;
    hp_forward_corrections corrections;
    const void *context;
} hp_forward_problem;

typedef struct hp_forward_options {
    hp_line_scalar damping;
    hp_line_scalar step_tolerance_mm;
    size_t quadratic_iterations;
    size_t max_iterations;
    hp_line_scalar minimum_determinant; // additional normal-matrix guard, zero disables
} hp_forward_options;

typedef enum hp_forward_status {
    HP_FORWARD_INVALID = -4,
    HP_FORWARD_NO_SEED = -3,
    HP_FORWARD_SINGULAR = -2,
    HP_FORWARD_OUTSIDE = -1,
    HP_FORWARD_ITERATION_LIMIT = 0,
    HP_FORWARD_CONVERGED = 1
} hp_forward_status;

typedef struct hp_forward_result {
    hp_line_scalar pos[3];
    hp_line_scalar cost; // half the sum of squared residuals in mm²
    size_t iterations;
    hp_forward_status status;
} hp_forward_result;

// Caller-owned scratch. One set of derivative buffers serves all iterations.
typedef struct hp_forward_workspace {
    double anchors[HP_FORWARD_MAX_AXES][3];
    double ranges[HP_FORWARD_MAX_AXES];
    hp_line_scalar residual[HP_FORWARD_MAX_AXES];
    hp_line_scalar jacobian[HP_FORWARD_MAX_AXES][3];
    hp_line_scalar hessian[HP_FORWARD_MAX_AXES][3][3];
    hp_line_scalar correction[HP_FORWARD_MAX_AXES];
    hp_line_scalar plus[HP_FORWARD_MAX_AXES];
    hp_line_scalar minus[HP_FORWARD_MAX_AXES];
} hp_forward_workspace;

static inline int hp_forward_valid(const hp_forward_problem *p)
{
    if (!p || p->axes < 3 || p->axes > HP_FORWARD_MAX_AXES || !p->lines
        || !p->home_mm || !p->payout_mm || p->anchor_mode < HP_ANCHORS_NONE
        || p->anchor_mode > HP_ANCHORS_CUBE_CORNER)
        return 0;
    for (size_t i = 0; i < p->axes; ++i) {
        const hp_line_geometry *line = &p->lines[i];
        if (!line->entry_mm || !(line->radius_mm >= 0) || !isfinite(line->radius_mm)
            || (line->radius_mm > 0 && (!line->swivel_axis || !(hp_norm3(line->swivel_axis) > 0)))
            || !isfinite(p->home_mm[i]) || !isfinite(p->payout_mm[i]))
            return 0;
        for (int j = 0; j < 3; ++j)
            if (!isfinite(line->entry_mm[j])
                || (line->radius_mm > 0 && !isfinite(line->swivel_axis[j])))
                return 0;
    }
    return 1;
}

// Analytic free-span gradient and swivel curvature. Only the payout
// correction is differenced. Its second derivatives are omitted from the
// quadratic approximation. Seed scoring and final cost need no differences.
static inline hp_line_scalar
hp_forward_evaluate_validated(const hp_forward_problem *p, const hp_line_scalar pos[3],
                              int order, hp_forward_workspace *w)
{
    if (!isfinite(pos[0]) || !isfinite(pos[1]) || !isfinite(pos[2]))
        return INFINITY;
    const hp_line_scalar step = (hp_line_scalar)1e-3;
    const hp_line_scalar minimum = sizeof(hp_line_scalar) == sizeof(float)
        ? (hp_line_scalar)1e-6 : (hp_line_scalar)1e-9;
    if (p->corrections) {
        p->corrections(p->context, pos, w->correction);
        if (order) {
            for (int j = 0; j < 3; ++j) {
                hp_line_scalar shifted[3] = {pos[0], pos[1], pos[2]};
                shifted[j] = pos[j] + step;
                p->corrections(p->context, shifted, w->plus);
                shifted[j] = pos[j] - step;
                p->corrections(p->context, shifted, w->minus);
                for (size_t i = 0; i < p->axes; ++i)
                    w->jacobian[i][j] = (w->plus[i] - w->minus[i]) / (2 * step);
            }
        }
    }

    hp_line_scalar cost = 0;
    for (size_t i = 0; i < p->axes; ++i) {
        hp_line_scalar exit_point[3];
        const hp_line_scalar length = hp_routed_length(&p->lines[i], pos, exit_point);
        const hp_line_scalar correction = p->corrections ? w->correction[i] : 0;
        const hp_line_scalar predicted = hp_relative_payout(length, p->home_mm[i], correction);
        const hp_line_scalar r = predicted - p->payout_mm[i];
        w->residual[i] = r;
        cost += (hp_line_scalar)0.5 * r * r;
        if (!order)
            continue;

        hp_line_scalar diff[3];
        for (int j = 0; j < 3; ++j)
            diff[j] = pos[j] - exit_point[j];
        const hp_line_scalar free_span = hp_norm3(diff);
        const hp_line_scalar inv = 1 / (free_span > minimum ? free_span : minimum);
        for (int j = 0; j < 3; ++j)
            w->jacobian[i][j] = diff[j] * inv + (p->corrections ? w->jacobian[i][j] : 0);
        if (order == 2) {
            hp_line_scalar normal[3];
            const hp_line_scalar turn = hp_routed_turn(&p->lines[i], pos, exit_point, normal) * inv;
            const hp_line_scalar inv3 = inv * inv * inv;
            for (int j = 0; j < 3; ++j)
                for (int k = 0; k < 3; ++k)
                    w->hessian[i][j][k] = (j == k ? inv : 0)
                        - diff[j] * diff[k] * inv3 - turn * normal[j] * normal[k];
        }
    }
    return cost;
}

// Order 0 fills the residual, 1 also the Jacobian, 2 also the Hessians.
static inline hp_line_scalar
hp_forward_evaluate(const hp_forward_problem *p, const hp_line_scalar pos[3],
                    int order, hp_forward_workspace *w)
{
    if (!w || !pos || order < 0 || order > 2 || !hp_forward_valid(p))
        return INFINITY;
    return hp_forward_evaluate_validated(p, pos, order, w);
}

// Solve (J'J + damping I) delta = -J'r by pivoted elimination. Use the
// embedded solver's operation order, including division after elimination.
static inline int
hp_forward_step(const hp_forward_workspace *w, size_t count,
                const hp_forward_options *options, hp_line_scalar delta[3])
{
    if (!w || !delta || !options || count < 3 || count > HP_FORWARD_MAX_AXES)
        return 0;
    hp_line_scalar m[3][4] = {{0}};
    for (size_t i = 0; i < count; ++i) {
        const hp_line_scalar *row = w->jacobian[i];
        for (int r = 0; r < 3; ++r) {
            for (int c = 0; c < 3; ++c)
                m[r][c] += row[r] * row[c];
            m[r][3] -= row[r] * w->residual[i];
        }
    }
    for (int j = 0; j < 3; ++j)
        m[j][j] += options->damping;
    if (options->minimum_determinant > 0) {
        const hp_line_scalar det =
              m[0][0] * (m[1][1] * m[2][2] - m[1][2] * m[2][1])
            - m[0][1] * (m[1][0] * m[2][2] - m[1][2] * m[2][0])
            + m[0][2] * (m[1][0] * m[2][1] - m[1][1] * m[2][0]);
        if (fabs(det) < options->minimum_determinant)
            return 0;
    }
    for (int i = 0; i < 3; ++i) {
        for (int r = i + 1; r < 3; ++r) {
            if (fabs(m[r][i]) > fabs(m[i][i])) {
                for (int c = i; c < 4; ++c) {
                    const hp_line_scalar tmp = m[i][c];
                    m[i][c] = m[r][c];
                    m[r][c] = tmp;
                }
            }
        }
        if (!isfinite(m[i][i]) || m[i][i] == 0)
            return 0;
        for (int r = 0; r < 3; ++r) {
            if (r == i)
                continue;
            const hp_line_scalar factor = m[r][i] / m[i][i];
            for (int c = i + 1; c < 4; ++c)
                m[r][c] -= m[i][c] * factor;
        }
    }
    for (int j = 0; j < 3; ++j) {
        delta[j] = m[j][3] / m[j][j];
        if (!isfinite(delta[j]))
            return 0;
    }
    return 1;
}

// Translation-only quadratic approximation of Mahnke and Caverly
// (https://doi.org/10.1007/978-3-031-94608-0_1), followed by damped
// least squares. The caller retains its policy for acceptable residual cost.
static inline hp_forward_result
hp_forward_solve(const hp_forward_problem *p, const hp_line_scalar initial[3],
                 const hp_forward_options *options, hp_forward_workspace *w)
{
    hp_forward_result result = {{0, 0, 0}, INFINITY, 0, HP_FORWARD_INVALID};
    if (!initial || !w || !options || !hp_forward_valid(p)
        || !isfinite(options->damping) || options->damping < 0
        || !isfinite(options->step_tolerance_mm) || options->step_tolerance_mm < 0
        || !isfinite(options->minimum_determinant) || options->minimum_determinant < 0)
        return result;
    for (int j = 0; j < 3; ++j)
        result.pos[j] = initial[j];

    // Seed from pinhole ranges at the entries. Compare each admissible
    // candidate with the actual routed lengths and full frozen corrections.
    for (size_t i = 0; i < p->axes; ++i) {
        const hp_line_scalar *entry = p->lines[i].entry_mm;
        for (int j = 0; j < 3; ++j)
            w->anchors[i][j] = entry[j];
        w->ranges[i] = (double)hp_norm3(entry) + (double)p->payout_mm[i];
    }
    const double (*anchors)[3] = (const double (*)[3])w->anchors;
    double candidates[3][3], normal[3];
    int planar = 0;
    const int count = hp_range_candidates(anchors, w->ranges, p->axes, candidates, normal, &planar);
    result.status = HP_FORWARD_NO_SEED;
    if (!count)
        return result;
    const double guess[3] = {initial[0], initial[1], initial[2]};
    for (int i = -1; i < count; ++i) {
        const double *candidate = i < 0 ? guess : candidates[i];
        if (!hp_forward_allowed(anchors, p->axes, p->anchor_mode, normal, planar, candidate))
            continue;
        hp_line_scalar trial[3];
        for (int j = 0; j < 3; ++j)
            trial[j] = (hp_line_scalar)candidate[j];
        const hp_line_scalar cost = hp_forward_evaluate_validated(p, trial, 0, w);
        if (cost < result.cost) {
            result.cost = cost;
            for (int j = 0; j < 3; ++j)
                result.pos[j] = trial[j];
        }
    }
    if (!isfinite(result.cost))
        return result;

    result.status = HP_FORWARD_ITERATION_LIMIT;
    size_t quadratic_steps = options->quadratic_iterations;
    while (result.iterations < options->max_iterations) {
        const int quadratic = result.iterations < quadratic_steps;
        result.cost = hp_forward_evaluate_validated(p, result.pos, quadratic ? 2 : 1, w);
        hp_line_scalar delta[3];
        if (!isfinite(result.cost) || !hp_forward_step(w, p->axes, options, delta)) {
            result.status = HP_FORWARD_SINGULAR;
            return result;
        }
        if (quadratic) {
            // Reuse J for the second solve with J + (H delta)/2.
            for (size_t i = 0; i < p->axes; ++i) {
                for (int j = 0; j < 3; ++j) {
                    const hp_line_scalar h = delta[0] * w->hessian[i][0][j]
                        + delta[1] * w->hessian[i][1][j] + delta[2] * w->hessian[i][2][j];
                    w->jacobian[i][j] += (hp_line_scalar)0.5 * h;
                }
            }
            if (!hp_forward_step(w, p->axes, options, delta)) {
                quadratic_steps = 0; // Retry this pose with the unmodified Jacobian.
                continue;
            }
        }
        double position[3];
        for (int j = 0; j < 3; ++j)
            position[j] = result.pos[j] + delta[j];
        hp_reflect_above(anchors[0], normal, planar, position);
        for (int j = 0; j < 3; ++j)
            result.pos[j] = (hp_line_scalar)position[j];
        ++result.iterations;
        if (hp_norm3(delta) < options->step_tolerance_mm) {
            result.status = HP_FORWARD_CONVERGED;
            break;
        }
    }

    result.cost = hp_forward_evaluate_validated(p, result.pos, 0, w);
    const double final_pos[3] = {result.pos[0], result.pos[1], result.pos[2]};
    if (!isfinite(result.cost))
        result.status = HP_FORWARD_INVALID;
    else if (!hp_forward_allowed(anchors, p->axes, p->anchor_mode, normal, planar, final_pos))
        result.status = HP_FORWARD_OUTSIDE;
    return result;
}
