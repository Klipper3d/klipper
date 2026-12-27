#pragma once

#include <math.h>
#include "line_transforms.h"
#include "swivel_pulley.h"

// The attachment offset is already subtracted from the anchor. All positions
// use the mover's fixed orientation. An ordinary point has zero radius.
typedef struct hp_line_geometry {
    const hp_line_scalar *entry_mm;
    const hp_line_scalar *swivel_axis;
    hp_line_scalar radius_mm;
} hp_line_geometry;

static inline hp_line_scalar hp_norm3(const hp_line_scalar v[3])
{
    // Keep the summation order of the embedded float and host double profiles.
    if (sizeof(hp_line_scalar) == sizeof(float))
        return sqrtf((float)(v[2]*v[2] + v[1]*v[1] + v[0]*v[0]));
    return (hp_line_scalar)sqrt(v[0]*v[0] + v[1]*v[1] + v[2]*v[2]);
}

// Provide both the complete routed length and the exit towards the mover.
// The length includes wrap. Only the free span determines its gradient.
static inline hp_line_scalar
hp_routed_length(const hp_line_geometry *line, const hp_line_scalar pos[3],
                 hp_line_scalar exit_point[3])
{
    if (line->radius_mm <= 0) {
        hp_line_scalar diff[3];
        for (int j = 0; j < 3; ++j) {
            exit_point[j] = line->entry_mm[j];
            diff[j] = pos[j] - exit_point[j];
        }
        return hp_norm3(diff);
    }
    double entry[3], axis[3], p[3], out[3];
    for (int j = 0; j < 3; ++j) {
        entry[j] = line->entry_mm[j];
        axis[j] = line->swivel_axis[j];
        p[j] = pos[j];
    }
    const double length = hp_swivel_length(entry, axis, line->radius_mm, p, out);
    for (int j = 0; j < 3; ++j)
        exit_point[j] = (hp_line_scalar)out[j];
    return (hp_line_scalar)length;
}

// How much curvature the turning fork removes along the wheel plane normal.
static inline hp_line_scalar
hp_routed_turn(const hp_line_geometry *line, const hp_line_scalar pos[3],
               const hp_line_scalar exit_point[3], hp_line_scalar normal[3])
{
    if (line->radius_mm <= 0) {
        normal[0] = normal[1] = normal[2] = 0;
        return 0;
    }
    double entry[3], axis[3], p[3], e[3], n[3];
    for (int j = 0; j < 3; ++j) {
        entry[j] = line->entry_mm[j];
        axis[j] = line->swivel_axis[j];
        p[j] = pos[j];
        e[j] = exit_point[j];
    }
    const double turn = hp_swivel_turn(entry, axis, line->radius_mm, p, e, n);
    for (int j = 0; j < 3; ++j)
        normal[j] = (hp_line_scalar)n[j];
    return (hp_line_scalar)turn;
}
