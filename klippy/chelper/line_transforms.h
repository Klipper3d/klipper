#pragma once

// One cable direction at a time. Lengths are in mm at the effector,
// forces are in N. Positive relative payout moves away from the anchor.
typedef double hp_line_scalar;

static inline hp_line_scalar
hp_relative_payout(hp_line_scalar routed_length, hp_line_scalar home_length,
                   hp_line_scalar correction)
{
    return (routed_length - home_length) + correction;
}

// The direction force is shared by all parallel lines and reeved spans.
// Convert rope extension back into a displacement of the effector.
static inline hp_line_scalar
hp_span_extension(hp_line_scalar direction_force, hp_line_scalar spring_rate,
                  hp_line_scalar reeving, hp_line_scalar parallel_lines)
{
    return direction_force / (spring_rate * reeving * reeving * parallel_lines);
}

// Total span extension combining L1 intrinsic rope stretch and L3 series
// structural compliance (mm/N, effector-equivalent per unit direction force).
// Structural compliance acts in series with the line and is never wound onto a spool (S4).
static inline hp_line_scalar
hp_total_span_extension(hp_line_scalar direction_force, hp_line_scalar spring_rate,
                        hp_line_scalar reeving, hp_line_scalar parallel_lines,
                        hp_line_scalar structural_compliance)
{
    hp_line_scalar rope_extension = (spring_rate > (hp_line_scalar)0)
        ? hp_span_extension(direction_force, spring_rate, reeving, parallel_lines)
        : (hp_line_scalar)0;
    return rope_extension + direction_force * structural_compliance;
}

// Additional motor-side payout when wound rope is strained and the loaded
// drum radius is smaller by the given fraction of its unloaded radius.
static inline hp_line_scalar
hp_storage_correction(hp_line_scalar rest_payout, hp_line_scalar winding_strain,
                      hp_line_scalar radius_loss_fraction)
{
    return rest_payout * (winding_strain + radius_loss_fraction)
        / (1 - radius_loss_fraction);
}
