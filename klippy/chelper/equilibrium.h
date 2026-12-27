#pragma once

#include <math.h>
#include "line_transforms.h"

// Static tensions for a requested force (3 rows) or normalized wrench
// (6 rows). The caller builds the matrix at frozen line exits and owns the
// output and scratch. Neither solver changes positions or winding history.
#ifndef HP_EQ_MAX_AXES
#define HP_EQ_MAX_AXES 8
#endif
#define HP_EQ_MAX_ROWS 6

typedef struct hp_force_problem {
    int rows;
    int axes;
    const hp_line_scalar *matrix;  // row-major, rows x axes
    const hp_line_scalar *load;    // rows, in N (moments divided by a radius)
    hp_line_scalar regularization;
    hp_line_scalar tolerance_n;
    int max_iterations;
} hp_force_problem;

typedef enum hp_force_result {
    HP_FORCE_INVALID = -1,
    HP_FORCE_ITERATION_LIMIT = 0, // a bounded estimate is available
    HP_FORCE_SOLVED = 1
} hp_force_result;

// A pulley direction is a unit column of force. Append the moment of this
// force about the mover centre, scaled by the RMS attachment radius. The
// adapter supplies its actual exit directions and normalized lever arms.
static inline void
hp_wrench_moment(hp_line_scalar *matrix, int axes, int axis,
                 hp_line_scalar rx, hp_line_scalar ry, hp_line_scalar rz)
{
    const hp_line_scalar ux = matrix[axis], uy = matrix[axes + axis], uz = matrix[2*axes + axis];
    matrix[3*axes + axis] = ry * uz - rz * uy;
    matrix[4*axes + axis] = rz * ux - rx * uz;
    matrix[5*axes + axis] = rx * uy - ry * ux;
}

typedef struct hp_force_limits {
    const hp_line_scalar *minimum;  // null means zero
    const hp_line_scalar *maximum;  // null means unbounded
    int ignore_pretension;
} hp_force_limits;

// Hardware conventions for the returned tensions in soft mode.
typedef enum hp_force_sign {
    HP_FORCE_TENSION_ONLY,
    HP_FORCE_SIGNED_IF_NEGATIVE_TARGET
} hp_force_sign;

// Solve the regularized dual in double precision even for a float controller.
// Only the lower triangle of factor is read.
typedef struct hp_force_dual {
    double factor[HP_EQ_MAX_ROWS * HP_EQ_MAX_ROWS];
    double y[HP_EQ_MAX_ROWS];
    int columns[HP_EQ_MAX_AXES];
} hp_force_dual;

typedef struct hp_box_workspace {
    hp_force_dual dual;
    double step[HP_EQ_MAX_AXES];
    unsigned char free_axis[HP_EQ_MAX_AXES];
} hp_box_workspace;

typedef struct hp_soft_workspace {
    hp_force_dual dual;
    hp_line_scalar projector[HP_EQ_MAX_AXES * HP_EQ_MAX_AXES];
    hp_line_scalar gradient[HP_EQ_MAX_AXES];
    hp_line_scalar delta[HP_EQ_MAX_AXES];
} hp_soft_workspace;

static inline int hp_force_valid(const hp_force_problem *p)
{
    if (!p || !p->matrix || !p->load || p->rows <= 0 || p->rows > HP_EQ_MAX_ROWS
        || p->axes <= 0 || p->axes > (int)HP_EQ_MAX_AXES || p->max_iterations < 0
        || !(p->regularization > 0) || !isfinite(p->regularization)
        || !(p->tolerance_n >= 0) || !isfinite(p->tolerance_n))
        return 0;
    for (int i = 0; i < p->rows; ++i)
        if (!isfinite(p->load[i]))
            return 0;
    for (int i = 0; i < p->rows * p->axes; ++i)
        if (!isfinite(p->matrix[i]))
            return 0;
    return 1;
}

// Factor A_free * A_free^T + regularization * I. Taking the Gram product in
// this order keeps the largest factor at 6 x 6 regardless of the axis count.
static inline void
hp_force_factor(const hp_force_problem *p, hp_force_dual *dual, int count)
{
    const int m = p->rows, n = p->axes;
    const hp_line_scalar *a = p->matrix;
    double *l = dual->factor;
    const double eps = sizeof(hp_line_scalar) == sizeof(float) ? 1e-7f : 1e-12;
    for (int r = 0; r < m; ++r) {
        for (int c = 0; c <= r; ++c) {
            double value = r == c ? p->regularization : 0;
            for (int j = 0; j < count; ++j) {
                const int i = dual->columns[j];
                value += (double)a[r*n + i] * (double)a[c*n + i];
            }
            for (int j = 0; j < c; ++j)
                value -= l[r*m + j] * l[c*m + j];
            l[r*m + c] = r == c ? sqrt(value > eps ? value : eps) : value / l[c*m + c];
        }
    }
}

// Replace the right hand side in y by the solution of L L^T y = rhs.
static inline void hp_force_solve_dual(hp_force_dual *dual, int rows)
{
    const double *l = dual->factor;
    double *y = dual->y;
    for (int i = 0; i < rows; ++i) {
        double s = y[i];
        for (int j = 0; j < i; ++j)
            s -= l[i*rows + j] * y[j];
        y[i] = s / l[i*rows + i];
    }
    for (int i = rows - 1; i >= 0; --i) {
        double s = y[i];
        for (int j = i + 1; j < rows; ++j)
            s -= l[j*rows + i] * y[j];
        y[i] = s / l[i*rows + i];
    }
}

static inline void hp_force_unbounded(const hp_force_problem *p, hp_force_dual *dual)
{
    for (int i = 0; i < p->axes; ++i)
        dual->columns[i] = i;
    hp_force_factor(p, dual, p->axes);
    for (int r = 0; r < p->rows; ++r)
        dual->y[r] = p->load[r];
    hp_force_solve_dual(dual, p->rows);
}

static inline double
hp_force_column(const hp_force_problem *p, const hp_force_dual *dual, int axis)
{
    double s = 0;
    for (int r = 0; r < p->rows; ++r)
        s += (double)p->matrix[r*p->axes + axis] * dual->y[r];
    return s;
}

// Minimize |A t - load|^2 + regularization |t|^2 subject to lower <= t <= upper.
// An infinite upper bound is allowed. The active set starts at the clamped
// unconstrained solution. Bound multipliers and the stopping tolerance are in N.
static inline hp_force_result
hp_solve_box_forces(const hp_force_problem *p, const hp_line_scalar *lower,
                    const hp_line_scalar *upper, hp_box_workspace *work, hp_line_scalar *t)
{
    if (!work || !t || !lower || !upper || !hp_force_valid(p))
        return HP_FORCE_INVALID;
    const int m = p->rows, n = p->axes;
    for (int i = 0; i < n; ++i)
        if (!isfinite(lower[i]) || !(upper[i] >= lower[i]))
            return HP_FORCE_INVALID;

    hp_force_dual *dual = &work->dual;
    hp_force_unbounded(p, dual);
    for (int i = 0; i < n; ++i) {
        t[i] = 0;
        for (int r = 0; r < m; ++r)
            t[i] = (hp_line_scalar)((double)t[i] + (double)p->matrix[r*n + i] * dual->y[r]);
        work->free_axis[i] = t[i] > lower[i] && t[i] < upper[i];
        if (t[i] <= lower[i])
            t[i] = lower[i];
        else if (t[i] >= upper[i])
            t[i] = upper[i];
    }

    for (int iteration = 0; iteration < p->max_iterations; ++iteration) {
        int count = 0;
        for (int i = 0; i < n; ++i)
            if (work->free_axis[i])
                dual->columns[count++] = i;
        for (int r = 0; r < m; ++r) {
            dual->y[r] = p->load[r];
            for (int i = 0; i < n; ++i)
                if (!work->free_axis[i])
                    dual->y[r] -= (double)p->matrix[r*n + i] * (double)t[i];
        }
        hp_force_factor(p, dual, count);
        hp_force_solve_dual(dual, m);

        // Advance the free tensions to the first blocking bound.
        double alpha = 1, limit = 0;
        int blocking = -1;
        for (int j = 0; j < count; ++j) {
            const int i = dual->columns[j];
            const double step = hp_force_column(p, dual, i) - (double)t[i];
            work->step[j] = step;
            const double bound = step > 0 ? upper[i] : lower[i];
            if (step != 0 && (bound - (double)t[i]) / step < alpha) {
                alpha = (bound - (double)t[i]) / step;
                blocking = i;
                limit = bound;
            }
        }
        if (alpha < 0)
            alpha = 0;
        for (int j = 0; j < count; ++j) {
            const int i = dual->columns[j];
            t[i] = (hp_line_scalar)((double)t[i] + alpha * work->step[j]);
        }
        if (blocking >= 0) {
            t[blocking] = (hp_line_scalar)limit;
            work->free_axis[blocking] = 0;
            // A released cable can immediately reach its opposite bound.
            // Other tensions still need to reach their optimum.
            continue;
        }

        // Release the bound with the largest inward multiplier.
        double worst = p->tolerance_n;
        int released = -1;
        for (int i = 0; i < n; ++i) {
            if (work->free_axis[i] || upper[i] <= lower[i])
                continue;
            double multiplier = t[i];
            for (int r = 0; r < m; ++r)
                multiplier -= (double)p->matrix[r*n + i] * dual->y[r];
            const double want = t[i] <= lower[i] ? -multiplier : multiplier;
            if (want > worst) {
                worst = want;
                released = i;
            }
        }
        if (released < 0)
            return HP_FORCE_SOLVED;
        work->free_axis[released] = 1;
    }
    return HP_FORCE_ITERATION_LIMIT;
}

// Firmware QP convention. Suppressing pretension preserves the upper
// limits. A conflicting pair of configured bounds is pinned to the minimum.
static inline hp_force_result
hp_solve_bounded_tensions(const hp_force_problem *p, const hp_force_limits *limits,
                          hp_box_workspace *work, hp_line_scalar *t)
{
    if (!p || !limits || p->axes <= 0 || p->axes > (int)HP_EQ_MAX_AXES)
        return HP_FORCE_INVALID;
    hp_line_scalar lower[HP_EQ_MAX_AXES], upper[HP_EQ_MAX_AXES];
    for (int i = 0; i < p->axes; ++i) {
        lower[i] = limits->ignore_pretension || !limits->minimum ? 0 : limits->minimum[i];
        upper[i] = limits->maximum ? limits->maximum[i] : INFINITY;
        if (upper[i] < lower[i])
            upper[i] = lower[i];
    }
    return hp_solve_box_forces(p, lower, upper, work, t);
}

// Tikhonov mode. Pretension is a soft target. The output is non-negative
// unless signed axes are enabled and their configured target is negative.
// Ignore pretension to use only the clamped minimum-norm solution.
// Columns of the regularized null projector reuse the
// factor of the unbounded solve.
static inline hp_force_result
hp_solve_soft_forces(const hp_force_problem *p, const hp_force_limits *limits,
                     hp_force_sign sign, hp_line_scalar damping,
                     hp_soft_workspace *work, hp_line_scalar *t)
{
    if (!limits || !work || !t || !hp_force_valid(p) || !(damping > 0) || !isfinite(damping))
        return HP_FORCE_INVALID;
    const hp_line_scalar *target = limits->minimum, *maximum = limits->maximum;
    const int m = p->rows, n = p->axes;
    for (int i = 0; i < n; ++i)
        if ((target && !isfinite(target[i])) || (maximum && !(maximum[i] >= 0)))
            return HP_FORCE_INVALID;
    hp_force_dual *dual = &work->dual;
    hp_force_unbounded(p, dual);
    for (int i = 0; i < n; ++i)
        t[i] = (hp_line_scalar)hp_force_column(p, dual, i);

    hp_force_result result = HP_FORCE_SOLVED;
    if (!limits->ignore_pretension) {
        result = HP_FORCE_ITERATION_LIMIT;
        for (int c = 0; c < n; ++c) {
            for (int r = 0; r < m; ++r)
                dual->y[r] = p->matrix[r*n + c];
            hp_force_solve_dual(dual, m);
            for (int r = 0; r < n; ++r)
                work->projector[r*n + c] = (hp_line_scalar)((r == c) - hp_force_column(p, dual, r));
        }
        for (int iteration = 0; iteration < p->max_iterations; ++iteration) {
            for (int i = 0; i < n; ++i) {
                hp_line_scalar g = (hp_line_scalar)0.1 * (t[i] - (target ? target[i] : 0));
                if (maximum && t[i] > maximum[i])
                    g += t[i] - maximum[i];
                if (target && t[i] < target[i])
                    g += t[i] - target[i];
                work->gradient[i] = g;
            }
            hp_line_scalar norm_sq = 0;
            for (int r = 0; r < n; ++r) {
                double d = 0;
                for (int c = 0; c < n; ++c)
                    d += (double)(work->projector[r*n + c] * work->gradient[c]);
                work->delta[r] = (hp_line_scalar)d;
                norm_sq += work->delta[r] * work->delta[r];
            }
            if (norm_sq < p->tolerance_n * p->tolerance_n) {
                result = HP_FORCE_SOLVED;
                break;
            }
            for (int i = 0; i < n; ++i)
                t[i] -= damping * work->delta[i];
        }
    }
    for (int i = 0; i < n; ++i) {
        if (t[i] < 0 && (sign == HP_FORCE_TENSION_ONLY || !target || target[i] >= 0))
            t[i] = 0;
        if (maximum && t[i] > maximum[i])
            t[i] = maximum[i];
    }
    return result;
}
