// Check for unwanted bed rotation on a radial move to the origin
//
// Copyright (C) 2026  Madison Steiner
//
// This file may be distributed under the terms of the GNU GPLv3 license.
//
// cd klippy/chelper
// gcc -O2 -I. ../../test/kin_polar.c kin_polar.c itersolve.c trapq.c -lm
// ./a.out

#include <assert.h>
#include <math.h>
#include <stdlib.h>
#include "itersolve.h"
#include "stepcompress.h"
#include "trapq.h"

struct stepper_kinematics *polar_stepper_alloc(char type);

// Count requests before step compression.
struct stepcompress {
    int dir, count;
};

int
stepcompress_get_step_dir(struct stepcompress *sc)
{
    return sc->dir;
}

int
stepcompress_commit(struct stepcompress *sc)
{
    return 0;
}

int
stepcompress_append(struct stepcompress *sc, int dir, double pt, double t)
{
    sc->dir = dir;
    sc->count++;
    return 0;
}

static void
check_radial(double ramp, int split)
{
    struct stepper_kinematics *sk = polar_stepper_alloc('a');
    struct stepcompress sc = { .dir = 1 };
    struct trapq *tq = trapq_alloc();
    itersolve_set_trapq(sk, tq, 2. * M_PI / 3200.);
    itersolve_set_position(sk, 0., 20., 0.);
    assert(sk->commanded_pos == M_PI / 2.);

    // Move from Y20 to Y0 at X0. The angle should remain constant.
    trapq_append(tq, 1., ramp, 1. - ramp, ramp, 0., 20., 0.
                 , 0., -1., 0., 0., 20., 80.);
    trapq_check_sentinels(tq);
    double end = 2. + ramp;
    if (split)
        assert(!itersolve_generate_steps(sk, &sc, end - .001));
    assert(!itersolve_generate_steps(sk, &sc, end));
    assert(!sc.count);
    assert(fabs(sk->commanded_pos - M_PI / 2.) < 1.e-12);
    trapq_free(tq);
    free(sk);
}

int
main(void)
{
    for (int split = 0; split < 2; split++) {
        check_radial(0., split);
        check_radial(.25, split);
    }
    return 0;
}
