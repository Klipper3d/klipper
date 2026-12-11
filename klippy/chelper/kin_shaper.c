// Kinematic input shapers to minimize motion vibrations in XY plane
//
// Copyright (C) 2019-2020  Kevin O'Connor <kevin@koconnor.net>
// Copyright (C) 2020-2025  Dmitry Butyugin <dmbutyugin@google.com>
//
// This file may be distributed under the terms of the GNU GPLv3 license.

#include <math.h> // sqrt, exp
#include <stddef.h> // offsetof
#include <stdlib.h> // malloc
#include <string.h> // memset
#include "compiler.h" // __visible
#include "itersolve.h" // struct stepper_kinematics
#include "trapq.h" // struct move


/****************************************************************
 * Shaper initialization
 ****************************************************************/

static const int KIN_FLAGS[3] = { AF_X, AF_Y, AF_Z };

struct shaper_pulses {
    int num_pulses, p_ind;
    struct {
        double t, a;
    } pulses[10];
};

// Shift pulses around 'mid-point' t=0 so that the input shaper is an identity
// transformation for constant-speed motion (i.e. input_shaper(v * T) = v * T)
static void
shift_pulses(struct shaper_pulses *sp)
{
    int i;
    double ts = 0.;
    for (i = 0; i < sp->num_pulses; ++i)
        ts += sp->pulses[i].a * sp->pulses[i].t;
    for (i = 0; i < sp->num_pulses; ++i)
        sp->pulses[i].t -= ts;
    // Find the first pulse with positive time
    for (i = 0; i < sp->num_pulses; ++i)
        if (sp->pulses[i].t > 0) break;
    sp->p_ind = i;
}

static int
init_shaper(int n, double a[], double t[], struct shaper_pulses *sp)
{
    if (n < 0 || n > ARRAY_SIZE(sp->pulses)) {
        sp->num_pulses = 0;
        return -1;
    }
    int i;
    // Check that pulses go in pulse time increasing order
    for (i = 1; i < n; ++i)
        if (t[i-1] >= t[i])
            return -1;
    double sum_a = 0.;
    for (i = 0; i < n; ++i)
        sum_a += a[i];
    double inv_a = 1. / sum_a;
    // Reverse pulses vs their traditional definition
    for (i = 0; i < n; ++i) {
        sp->pulses[n-i-1].a = a[i] * inv_a;
        sp->pulses[n-i-1].t = -t[i];
    }
    sp->num_pulses = n;
    shift_pulses(sp);
    return 0;
}


/****************************************************************
 * Generic position calculation via shaper convolution
 ****************************************************************/

static inline double
get_axis_position(struct move *m, int axis, double move_time)
{
    double axis_r = m->axes_r.axis[axis - 'x'];
    double start_pos = m->start_pos.axis[axis - 'x'];
    double move_dist = move_get_distance(m, move_time);
    return start_pos + axis_r * move_dist;
}

// Calculate the position from the convolution of the shaper with input signal
static inline double
calc_position(struct move *m, int axis, double move_time
              , struct shaper_pulses *sp)
{
    double res = 0.;
    int num_pulses = sp->num_pulses, i;
    struct move *prev = m;
    double t = move_time;
    for (i = sp->p_ind - 1; i >= 0; --i) {
        t += sp->pulses[i].t;
        while (likely(t < 0.)) {
            prev = list_prev_entry(prev, node);
            t += prev->move_t;
        }
        res += sp->pulses[i].a * get_axis_position(prev, axis, t);
        t -= sp->pulses[i].t;
    }
    t = move_time;
    for (i = sp->p_ind; i < num_pulses; ++i) {
        t += sp->pulses[i].t;
        while (likely(t > m->move_t)) {
            t -= m->move_t;
            m = list_next_entry(m, node);
        }
        res += sp->pulses[i].a * get_axis_position(m, axis, t);
        t -= sp->pulses[i].t;
    }
    return res;
}


/****************************************************************
 * Kinematics-related shaper code
 ****************************************************************/

#define DUMMY_T 500.0

struct input_shaper {
    struct stepper_kinematics sk;
    struct stepper_kinematics *orig_sk;
    struct move m;
    struct shaper_pulses sp[3];
};

static inline double
shaper_forward_orig(struct input_shaper *is, struct move *m, double move_time)
{
    is->m.node.next = m->node.next;
    is->m.print_time = (m->node.next != NULL)
        ? (m->print_time + move_time - DUMMY_T)
        : 0.;
    double res = is->orig_sk->calc_position_cb(is->orig_sk, &is->m, DUMMY_T);
    is->m.node.next = NULL;
    is->m.print_time = 0.;
    return res;
}

// Optimized calc_position when only x axis is needed
static double
shaper_x_calc_position(struct stepper_kinematics *sk, struct move *m
                       , double move_time)
{
    struct input_shaper *is = container_of(sk, struct input_shaper, sk);
    struct shaper_pulses *sx = &is->sp[0];
    if (!sx->num_pulses)
        return is->orig_sk->calc_position_cb(is->orig_sk, m, move_time);
    is->m.start_pos.x = calc_position(m, 'x', move_time, sx);
    return shaper_forward_orig(is, m, move_time);
}

// Optimized calc_position when only y axis is needed
static double
shaper_y_calc_position(struct stepper_kinematics *sk, struct move *m
                       , double move_time)
{
    struct input_shaper *is = container_of(sk, struct input_shaper, sk);
    struct shaper_pulses *sy = &is->sp[1];
    if (!sy->num_pulses)
        return is->orig_sk->calc_position_cb(is->orig_sk, m, move_time);
    is->m.start_pos.y = calc_position(m, 'y', move_time, sy);
    return shaper_forward_orig(is, m, move_time);
}

// Optimized calc_position when only z axis is needed
static double
shaper_z_calc_position(struct stepper_kinematics *sk, struct move *m
                       , double move_time)
{
    struct input_shaper *is = container_of(sk, struct input_shaper, sk);
    struct shaper_pulses *sz = &is->sp[2];
    if (!sz->num_pulses)
        return is->orig_sk->calc_position_cb(is->orig_sk, m, move_time);
    is->m.start_pos.z = calc_position(m, 'z', move_time, sz);
    return shaper_forward_orig(is, m, move_time);
}

// General calc_position for all x, y, and z axes
static double
shaper_xyz_calc_position(struct stepper_kinematics *sk, struct move *m
                         , double move_time)
{
    struct input_shaper *is = container_of(sk, struct input_shaper, sk);
    if (!is->sp[0].num_pulses && !is->sp[1].num_pulses && !is->sp[2].num_pulses)
        return is->orig_sk->calc_position_cb(is->orig_sk, m, move_time);
    is->m.start_pos = move_get_coord(m, move_time);
    if (is->sp[0].num_pulses)
        is->m.start_pos.x = calc_position(m, 'x', move_time, &is->sp[0]);
    if (is->sp[1].num_pulses)
        is->m.start_pos.y = calc_position(m, 'y', move_time, &is->sp[1]);
    if (is->sp[2].num_pulses)
        is->m.start_pos.z = calc_position(m, 'z', move_time, &is->sp[2]);
    return shaper_forward_orig(is, m, move_time);
}

// A callback that forwards post_cb call to the original kinematics
static void
shaper_commanded_pos_post_fixup(struct stepper_kinematics *sk)
{
    struct input_shaper *is = container_of(sk, struct input_shaper, sk);
    is->orig_sk->commanded_pos = sk->commanded_pos;
    is->orig_sk->post_cb(is->orig_sk);
    sk->commanded_pos = is->orig_sk->commanded_pos;
}

static void
shaper_note_generation_time(struct input_shaper *is)
{
    double pre_active = 0., post_active = 0.;
    struct shaper_pulses *sx = &is->sp[0];
    if ((is->sk.active_flags & AF_X) && sx->num_pulses) {
        pre_active = sx->pulses[sx->num_pulses-1].t;
        post_active = -sx->pulses[0].t;
    }
    struct shaper_pulses *sy = &is->sp[1];
    if ((is->sk.active_flags & AF_Y) && sy->num_pulses) {
        pre_active = sy->pulses[sy->num_pulses-1].t > pre_active
            ? sy->pulses[sy->num_pulses-1].t : pre_active;
        post_active = -sy->pulses[0].t > post_active
            ? -sy->pulses[0].t : post_active;
    }
    struct shaper_pulses *sz = &is->sp[2];
    if ((is->sk.active_flags & AF_Z) && sz->num_pulses) {
        pre_active = sz->pulses[sz->num_pulses-1].t > pre_active
            ? sz->pulses[sz->num_pulses-1].t : pre_active;
        post_active = -sz->pulses[0].t > post_active
            ? -sz->pulses[0].t : post_active;
    }
    is->sk.gen_steps_pre_active = pre_active;
    is->sk.gen_steps_post_active = post_active;
}

void __visible
input_shaper_update_sk(struct stepper_kinematics *sk)
{
    struct input_shaper *is = container_of(sk, struct input_shaper, sk);
    int kin_flags = is->orig_sk->active_flags & (AF_X | AF_Y | AF_Z);
    if (kin_flags == AF_X)
        is->sk.calc_position_cb = shaper_x_calc_position;
    else if (kin_flags == AF_Y)
        is->sk.calc_position_cb = shaper_y_calc_position;
    else if (kin_flags == AF_Z)
        is->sk.calc_position_cb = shaper_z_calc_position;
    else
        is->sk.calc_position_cb = shaper_xyz_calc_position;
    is->sk.active_flags = is->orig_sk->active_flags;
    shaper_note_generation_time(is);
}

int __visible
input_shaper_set_sk(struct stepper_kinematics *sk
                    , struct stepper_kinematics *orig_sk)
{
    struct input_shaper *is = container_of(sk, struct input_shaper, sk);
    if (orig_sk->active_flags == AF_X)
        is->sk.calc_position_cb = shaper_x_calc_position;
    else if (orig_sk->active_flags == AF_Y)
        is->sk.calc_position_cb = shaper_y_calc_position;
    else if (orig_sk->active_flags == AF_Z)
        is->sk.calc_position_cb = shaper_z_calc_position;
    else if (orig_sk->active_flags & (AF_X | AF_Y | AF_Z))
        is->sk.calc_position_cb = shaper_xyz_calc_position;
    else
        return -1;
    is->sk.active_flags = orig_sk->active_flags;
    is->orig_sk = orig_sk;
    is->sk.commanded_pos = orig_sk->commanded_pos;
    is->sk.last_flush_time = orig_sk->last_flush_time;
    is->sk.last_move_time = orig_sk->last_move_time;
    if (orig_sk->post_cb) {
        is->sk.post_cb = shaper_commanded_pos_post_fixup;
    }
    return 0;
}

int __visible
input_shaper_set_shaper_params(struct stepper_kinematics *sk, char axis
                               , int n, double a[], double t[])
{
    int axis_ind = axis-'x';
    if (axis_ind < 0 || axis_ind >= ARRAY_SIZE(KIN_FLAGS))
        return -1;
    struct input_shaper *is = container_of(sk, struct input_shaper, sk);
    struct shaper_pulses *sp = &is->sp[axis_ind];
    int status = 0;
    // Ignore input shaper update if the axis is not active
    if (is->orig_sk->active_flags & KIN_FLAGS[axis_ind]) {
        status = init_shaper(n, a, t, sp);
        shaper_note_generation_time(is);
    }
    return status;
}

// Bounds-checked convolution for timeline integration across shaper pre/post tails
static inline double
calc_position_safe(struct trapq *tq, struct move *m, int axis, double move_time,
                   struct shaper_pulses *sp)
{
    struct move *head_sentinel = list_first_entry(&tq->moves, struct move, node);
    struct move *tail_sentinel = list_last_entry(&tq->moves, struct move, node);
    double res = 0.;
    int num_pulses = sp->num_pulses;
    struct move *prev = m;
    double t = move_time;
    for (int i = sp->p_ind - 1; i >= 0; --i) {
        t += sp->pulses[i].t;
        double eval_t = t;
        while (eval_t < 0.) {
            struct move *p = list_prev_entry(prev, node);
            if (prev == head_sentinel || p == head_sentinel) {
                eval_t = 0.;
                break;
            }
            prev = p;
            t += prev->move_t;
            eval_t = t;
        }
        double pos = (prev == head_sentinel)
            ? get_axis_position(m, axis, 0.)
            : get_axis_position(prev, axis, eval_t);
        res += sp->pulses[i].a * pos;
        t -= sp->pulses[i].t;
    }
    t = move_time;
    struct move *next = m;
    for (int i = sp->p_ind; i < num_pulses; ++i) {
        t += sp->pulses[i].t;
        double eval_t = t;
        while (eval_t > next->move_t) {
            if (next == tail_sentinel) {
                eval_t = 0.;
                break;
            }
            t -= next->move_t;
            eval_t = t;
            next = list_next_entry(next, node);
        }
        res += sp->pulses[i].a * get_axis_position(next, axis, eval_t);
        t -= sp->pulses[i].t;
    }
    return res;
}

static inline int
is_shaper_sk(struct stepper_kinematics *sk)
{
    if (!sk)
        return 0;
    return sk->calc_position_cb == shaper_x_calc_position
        || sk->calc_position_cb == shaper_y_calc_position
        || sk->calc_position_cb == shaper_z_calc_position
        || sk->calc_position_cb == shaper_xyz_calc_position;
}

int __visible
input_shaper_calc_coord(struct stepper_kinematics *sk, struct trapq *tq,
                        struct move *m, double move_time, struct coord *out)
{
    if (!m || !out)
        return 0;
    *out = move_get_coord(m, move_time);
    if (!is_shaper_sk(sk) || !tq)
        return 0;
    struct input_shaper *is = container_of(sk, struct input_shaper, sk);
    int active = 0;
    if (is->sp[0].num_pulses) {
        out->x = calc_position_safe(tq, m, 'x', move_time, &is->sp[0]);
        active = 1;
    }
    if (is->sp[1].num_pulses) {
        out->y = calc_position_safe(tq, m, 'y', move_time, &is->sp[1]);
        active = 1;
    }
    if (is->sp[2].num_pulses) {
        out->z = calc_position_safe(tq, m, 'z', move_time, &is->sp[2]);
        active = 1;
    }
    return active;
}

struct stepper_kinematics * __visible
input_shaper_alloc(void)
{
    struct input_shaper *is = malloc(sizeof(*is));
    memset(is, 0, sizeof(*is));
    is->m.move_t = 2. * DUMMY_T;
    return &is->sk;
}
