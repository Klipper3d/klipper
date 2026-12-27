#pragma once

#include "line_transforms.h"
#include "sheave_route.h"
#include "spool_history.h"

// Static model of one cable direction. Each of the parallel paths has U
// carrying legs, a drum-side guy and possibly some additional loaded rope
// between fixtures on the mover. All lengths are in mm. The guy is at the
// proximal tension. The mover return uses the mean carrying-leg tension.
// Wrapped rope stored on a wheel or drum is outside the elastic free spans.
typedef struct hp_span_model {
    hp_line_scalar reeving;
    hp_line_scalar parallel_lines;
    hp_line_scalar guy_mm;
    hp_line_scalar mover_return_mm;
    hp_line_scalar rope_ea_n;
    hp_line_scalar structural_mm_per_n;
    hp_line_scalar minimum_length_mm; // optional singularity guard for a zero-length span
} hp_span_model;

typedef struct hp_winding_model {
    hp_line_scalar radius_mm;
    hp_line_scalar flattening;
    int strained;
    int tracked;
} hp_winding_model;

// A caller may retain the intermediate quantities for tests and diagnostics.
// Rest and motor payout have the same home reference. The adapter owns steps
// and rounding. State is only committed when the caller accepts an actual move.
typedef struct hp_axis_prediction {
    hp_line_scalar spring_length_mm;
    hp_line_scalar strand_n;
    hp_line_scalar proximal_n;
    hp_line_scalar span_correction_mm;
    hp_line_scalar rest_payout_mm;
    double winding_omr;
    hp_line_scalar storage_correction_mm;
    hp_line_scalar correction_mm;
    hp_line_scalar payout_mm;
} hp_axis_prediction;

static inline hp_line_scalar
hp_spring_length(const hp_span_model *span, hp_line_scalar routed_mm)
{
    return routed_mm * span->reeving + span->guy_mm + span->mover_return_mm;
}

static inline hp_line_scalar
hp_extension_at_length(const hp_span_model *span, hp_line_scalar spring_length_mm,
                       hp_line_scalar direction_n)
{
    if (spring_length_mm < span->minimum_length_mm)
        spring_length_mm = span->minimum_length_mm;
    const hp_line_scalar spring_k = spring_length_mm > 0 ? span->rope_ea_n / spring_length_mm : 0;
    return hp_total_span_extension(direction_n, spring_k, span->reeving,
                                   span->parallel_lines, span->structural_mm_per_n);
}

static inline hp_line_scalar
hp_span_at_distance(const hp_span_model *span, hp_line_scalar routed_mm, hp_line_scalar direction_n)
{
    return hp_extension_at_length(span, hp_spring_length(span, routed_mm), direction_n);
}

static inline hp_line_scalar
hp_strand_at_drum(const hp_span_model *span, hp_line_scalar direction_n,
                  const hp_sheave_route *route)
{
    if (!route || !route->count)
        return direction_n / (span->reeving * span->parallel_lines);
    return (hp_line_scalar)hp_proximal_tension(direction_n / span->parallel_lines,
        route->carrying_before, route->contacts, route->count);
}

static inline double
hp_winding_omr(const hp_span_model *span, const hp_winding_model *winding,
               hp_line_scalar proximal_n)
{
    return winding->tracked
        ? hp_spool_one_minus_rho_strand(proximal_n, winding->radius_mm,
            winding->flattening, winding->strained, span->rope_ea_n) : 0;
}

// Adapters validate the machine dimensions and the contact count when accepting
// a configuration or a frozen contact snapshot. A null spool previews rest payout
// only, even when tracking the winding tension for a later commit.
// Returns nonzero for a finite prediction. If the spool preview fails, the
// caller can still inspect the independent span and winding terms.
static inline int
hp_predict_axis(const hp_span_model *span, const hp_winding_model *winding,
                hp_line_scalar routed_mm, hp_line_scalar direction_n,
                hp_line_scalar home_mm, hp_line_scalar home_extension_mm,
                const hp_sheave_route *route, const hp_spool_axis_state *spool,
                hp_axis_prediction *out)
{
    out->spring_length_mm = hp_spring_length(span, routed_mm);
    out->strand_n = direction_n / (span->reeving * span->parallel_lines);
    out->proximal_n = hp_strand_at_drum(span, direction_n, route);
    out->span_correction_mm = home_extension_mm
        - hp_extension_at_length(span, out->spring_length_mm, direction_n);
    if (route && route->count && span->rope_ea_n > 0) {
        out->span_correction_mm -= (out->proximal_n - out->strand_n)
            * span->guy_mm / (span->rope_ea_n * span->reeving);
    }
    out->rest_payout_mm = hp_relative_payout(routed_mm, home_mm, out->span_correction_mm);
    out->winding_omr = hp_winding_omr(span, winding, out->proximal_n);
    out->storage_correction_mm = 0;
    if (spool && winding->tracked) {
        const double enc = hp_spool_preview_enc(spool, out->rest_payout_mm, out->winding_omr);
        out->storage_correction_mm = (hp_line_scalar)(enc - (double)out->rest_payout_mm);
    }
    out->correction_mm = out->span_correction_mm + out->storage_correction_mm;
    out->payout_mm = hp_relative_payout(routed_mm, home_mm, out->correction_mm);
    return isfinite(out->payout_mm) && isfinite(out->winding_omr) && isfinite(out->proximal_n);
}
