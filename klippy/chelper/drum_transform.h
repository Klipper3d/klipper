#pragma once

#include <math.h>
#include "line_transforms.h"

// One axis, with motor travel measured in arbitrary encoder units. The speed
// scale includes gearing and reeving. Lines sharing a drum affect buildup
// only. Parallel lines on separate drums do not change either coefficient.
typedef struct hp_drum {
    hp_line_scalar radius_mm;
    hp_line_scalar units_per_mm;
    hp_line_scalar k0;  // encoder units per mm of radius change
    hp_line_scalar k2;  // change in squared radius per mm paid out
} hp_drum;

// units_times_radius = U * encoder units per drum rotation / (2 pi).
// Supply a positive radius and scale. The adapter chooses its tolerance
// for retaining the constant-radius branch near zero buildup.
static inline hp_drum
hp_drum_model(hp_line_scalar radius_mm, hp_line_scalar units_times_radius,
              hp_line_scalar reeving, hp_line_scalar lines_per_spool,
              hp_line_scalar buildup, hp_line_scalar epsilon)
{
    hp_drum drum;
    drum.radius_mm = radius_mm;
    drum.units_per_mm = units_times_radius / radius_mm;
    drum.k2 = -(reeving * lines_per_spool) * buildup;
    if (drum.k2 >= -epsilon && drum.k2 <= epsilon) {
        drum.k2 = 0;
        drum.k0 = 0;
    } else {
        drum.k0 = 2 * units_times_radius / drum.k2;
    }
    return drum;
}

// Fractional encoder readings are valid. Only the motion adapter rounds
// to whole steps. Factoring the difference of squares retains small moves.
static inline hp_line_scalar
hp_drum_payout(const hp_drum *drum, hp_line_scalar motor)
{
    if (drum->k2 == 0)
        return motor / drum->units_per_mm;
    const hp_line_scalar dr = motor / drum->k0;
    return dr * (2 * drum->radius_mm + dr) / drum->k2;
}

enum hp_drum_limit { HP_DRUM_REJECT, HP_DRUM_CLAMP };

// Invert on the branch with nonnegative radius. Klipper stops at the last
// representable angle. RRF and Flex propagate an invalid request as NaN.
static inline hp_line_scalar
hp_drum_motor(const hp_drum *drum, hp_line_scalar payout_mm, enum hp_drum_limit limit)
{
    if (drum->k2 == 0)
        return payout_mm * drum->units_per_mm;
    const hp_line_scalar r = drum->radius_mm;
    const hp_line_scalar square = r * r + payout_mm * drum->k2;
    if (square < 0 && limit == HP_DRUM_CLAMP)
        return -drum->k0 * r;
#ifdef HP_DRUM_SQRT
    const hp_line_scalar radius = HP_DRUM_SQRT(square);
#else
    const hp_line_scalar radius = sizeof(hp_line_scalar) == sizeof(float)
        ? (hp_line_scalar)sqrtf((float)square) : (hp_line_scalar)sqrt(square);
#endif
    return payout_mm * (drum->k0 * drum->k2) / (radius + r);
}
