// Check pressure advance smoothing on a long extrusion
//
// Copyright (C) 2026  Madison Steiner
//
// This file may be distributed under the terms of the GNU GPLv3 license.
//
// cd klippy/chelper
// gcc -O2 -I. ../../test/kin_extruder.c kin_extruder.c trapq.c -lm
// ./a.out

#include <assert.h>
#include <math.h>
#include <stddef.h>
#include "itersolve.h"
#include "trapq.h"

struct stepper_kinematics *extruder_stepper_alloc(void);
void extruder_stepper_free(struct stepper_kinematics *sk);
void extruder_set_pressure_advance(struct stepper_kinematics *sk
                                   , double time, double pa, double smooth);

static void
check_extrusion(int with_xy)
{
    // Extrude 40 mm at 4 mm/min with a 1 ms smoothing window.
    double v = 4. / 60., accel = 10., ramp = v / accel, h = .0005;
    struct stepper_kinematics *sk = extruder_stepper_alloc();
    extruder_set_pressure_advance(sk, 0., .040, 2. * h);
    struct trapq *tq = trapq_alloc();
    trapq_append(tq, 1., ramp, 600. - ramp, ramp, 0., 0., 0.
                 , 1., with_xy, 0., 0., v, accel);
    trapq_check_sentinels(tq);
    struct move *m = list_first_entry(&tq->moves, struct move, node);
    while (!m->start_v)
        m = list_next_entry(m, node);

    // Symmetric smoothing preserves the linear position during cruise.
    double pa = with_xy ? .040 : 0.;
    for (int i = 1; i < 60000; i++) {
        double t = i * .01;
        double pos = sk->calc_position_cb(sk, m, t);
        assert(fabs(pos - v * (.5 * ramp + t + pa)) < 1.e-8);
    }

    // At either end of cruise, only half the window overlaps a ramp.
    // Integrate the extra terms +/- accel*t^2/2 and -pa*accel*abs(t).
    double start = sk->calc_position_cb(sk, m, 0.);
    double end = sk->calc_position_cb(sk, m, m->move_t);
    double offset = pa * (v - accel * h / 6.);
    double dist = .5 * ramp * v + accel * h * h / 24.;
    assert(fabs(start - (dist + offset)) < 1.e-9);
    assert(fabs(end - (40. - dist + offset)) < 1.e-9);
    trapq_free(tq);
    extruder_stepper_free(sk);
}

int
main(void)
{
    check_extrusion(0);
    check_extrusion(1);
    return 0;
}
