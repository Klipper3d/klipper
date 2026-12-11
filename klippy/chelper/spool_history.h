#pragma once
#include <stddef.h>
#include <stdint.h>
#include <math.h>

/*
 * Bounded LIFO winding history (S5) and prewound initial storage tension (S6)
 * for one Hangprinter cable axis.
 *
 * Units are signed effector-equivalent millimetres from the encoder origin
 * (positive = line paid out away from the drum, negative = wound onto drum).
 *
 * Embedded consumers (such as RepRapFirmware on 32-bit MCUs) may override
 * HP_SPOOL_MAX_COILS (e.g. 64) and HP_SPOOL_COIL_SCALAR (e.g. float) before
 * including this header. Storing (geom_mm, deficit_mm) where
 *   deficit_mm = geom_mm - rest_mm = geom_mm * (1 - rho) >= 0
 * avoids catastrophic cancellation even when HP_SPOOL_COIL_SCALAR is float.
 */

#ifndef HP_SPOOL_MAX_COILS
#define HP_SPOOL_MAX_COILS 256u
#endif

#ifndef HP_SPOOL_COIL_SCALAR
#define HP_SPOOL_COIL_SCALAR double
#endif

#define HP_SPOOL_COIL_MERGE_TOL 1e-6
#define HP_SPOOL_MAX_OMR 0.999999
#define HP_SPOOL_FLAG_ACTIVE 1u
#define HP_SPOOL_FLAG_UNCERTAIN 2u

typedef struct hp_spool_coil {
    HP_SPOOL_COIL_SCALAR geom_mm;
    HP_SPOOL_COIL_SCALAR deficit_mm;
} hp_spool_coil;

typedef struct hp_spool_axis_state {
    double enc_mm;
    double rest_mm;
    double rho_init;
    double omr_init;
    uint16_t count;
    uint16_t flags;
    uint32_t reserved;
    hp_spool_coil coils[HP_SPOOL_MAX_COILS];
} hp_spool_axis_state;

static inline double
hp_spool_clamp_omr(double omr)
{
    if (!isfinite(omr))
        return NAN;
    if (omr <= 0.0)
        return 0.0;
    if (omr >= HP_SPOOL_MAX_OMR)
        return HP_SPOOL_MAX_OMR;
    return omr;
}

static inline double
hp_spool_rho_from_omr(double omr)
{
    double c = hp_spool_clamp_omr(omr);
    return isfinite(c) ? (1.0 - c) : NAN;
}

/*
 * Cancellation-free calculation of (1 - rho) for one strand tension T_s (N):
 *   sink   = min(K * T_s / R^2, 0.5)
 *   strain = T_s / EA   (when strained_storage != 0)
 *   rho    = (1 - sink) / (1 + strain)
 *   1-rho  = (strain + sink) / (1 + strain)
 */
static inline double
hp_spool_one_minus_rho_strand(double strand_tension_n, double spool_radius_mm,
                              double spool_flattening, int strained_storage,
                              double ea_n)
{
    if (!isfinite(strand_tension_n) || !isfinite(spool_flattening))
        return NAN;
    if (spool_flattening > 0.0 && !isfinite(spool_radius_mm))
        return NAN;
    if (strained_storage && !isfinite(ea_n))
        return NAN;

    double t = strand_tension_n > 0.0 ? strand_tension_n : 0.0;
    double sink = 0.0;
    if (spool_flattening > 0.0 && spool_radius_mm > 1e-9) {
        sink = (spool_flattening * t) / (spool_radius_mm * spool_radius_mm);
        if (sink > 0.5)
            sink = 0.5;
    }
    double strain = (strained_storage && ea_n > 0.0) ? (t / ea_n) : 0.0;
    return hp_spool_clamp_omr((strain + sink) / (1.0 + strain));
}

static inline double
hp_spool_axis_omr(double axis_tension_n, double mechanical_advantage,
                  double lines_per_axis, double spool_radius_mm,
                  double spool_flattening, int strained_storage, double ea_n)
{
    if (!isfinite(axis_tension_n) || !isfinite(mechanical_advantage)
        || !isfinite(lines_per_axis))
        return NAN;
    double ma = mechanical_advantage > 1e-9 ? mechanical_advantage : 1.0;
    double strands = lines_per_axis > 1e-9 ? lines_per_axis : 1.0;
    return hp_spool_one_minus_rho_strand(
        axis_tension_n / (ma * strands),
        spool_radius_mm, spool_flattening, strained_storage, ea_n);
}

static inline double
hp_spool_coil_omr(const hp_spool_coil *c)
{
    double g = (double)c->geom_mm;
    if (!(g > 0.0))
        return 0.0;
    double omr = (double)c->deficit_mm / g;
    if (omr <= 0.0)
        return 0.0;
    if (omr >= HP_SPOOL_MAX_OMR)
        return HP_SPOOL_MAX_OMR;
    return omr;
}

static inline void
hp_spool_store_coil(hp_spool_coil *dst, double geom_mm, double deficit_mm)
{
    if (!(geom_mm > 0.0)) {
        dst->geom_mm = (HP_SPOOL_COIL_SCALAR)0.0;
        dst->deficit_mm = (HP_SPOOL_COIL_SCALAR)0.0;
        return;
    }
    double d = deficit_mm;
    if (d < 0.0)
        d = 0.0;
    double max_def = geom_mm * HP_SPOOL_MAX_OMR;
    if (d > max_def)
        d = max_def;
    dst->geom_mm = (HP_SPOOL_COIL_SCALAR)geom_mm;
    dst->deficit_mm = (HP_SPOOL_COIL_SCALAR)d;
}

static inline void
hp_spool_axis_init(hp_spool_axis_state *s, double omr_init, int active)
{
    if (!s)
        return;
    double omr = isfinite(omr_init) ? hp_spool_clamp_omr(omr_init) : 0.0;
    s->enc_mm = 0.0;
    s->rest_mm = 0.0;
    s->omr_init = omr;
    s->rho_init = 1.0 - omr;
    s->count = 0u;
    s->flags = active ? (uint16_t)HP_SPOOL_FLAG_ACTIVE : 0u;
    s->reserved = 0u;
}

static inline void
hp_spool_mark_uncertain(hp_spool_axis_state *s, int uncertain)
{
    if (!s)
        return;
    if (uncertain)
        s->flags |= (uint16_t)HP_SPOOL_FLAG_UNCERTAIN;
    else
        s->flags &= (uint16_t)~HP_SPOOL_FLAG_UNCERTAIN;
}

static inline int
hp_spool_rebase_pair(double *primary, double *secondary, double next_primary)
{
    if (!primary || !secondary || !isfinite(next_primary)
        || !isfinite(*primary) || !isfinite(*secondary))
        return 0;
    double delta = next_primary - *primary;
    double next_secondary = *secondary + delta;
    if (!isfinite(delta) || !isfinite(next_secondary))
        return 0;
    *primary = next_primary;
    *secondary = next_secondary;
    return 1;
}

static inline int
hp_spool_rebase_enc(hp_spool_axis_state *s, double new_enc_mm)
{
    return s ? hp_spool_rebase_pair(&s->enc_mm, &s->rest_mm, new_enc_mm) : 0;
}

static inline int
hp_spool_rebase_rest(hp_spool_axis_state *s, double new_rest_mm)
{
    return s ? hp_spool_rebase_pair(&s->rest_mm, &s->enc_mm, new_rest_mm) : 0;
}

static inline double
hp_spool_preview_enc(const hp_spool_axis_state *s, double target_rest_mm,
                     double omr_now)
{
    if (!s || !isfinite(target_rest_mm) || !isfinite(omr_now)
        || !isfinite(s->enc_mm) || !isfinite(s->rest_mm) || !isfinite(s->rho_init))
        return NAN;
    if (!(s->flags & HP_SPOOL_FLAG_ACTIVE))
        return target_rest_mm;

    double omr = hp_spool_clamp_omr(omr_now);
    double rho_now = 1.0 - omr;
    double rho_init = s->rho_init > 1e-6 ? s->rho_init : 1.0;
    double d_rest = target_rest_mm - s->rest_mm;
    if (d_rest == 0.0)
        return s->enc_mm;
    if (d_rest < 0.0)
        return s->enc_mm + d_rest / rho_now;

    double rem = d_rest;
    double d_enc = 0.0;
    uint16_t count = s->count <= (uint16_t)HP_SPOOL_MAX_COILS
                         ? s->count
                         : (uint16_t)HP_SPOOL_MAX_COILS;
    for (uint16_t k = count; k > 0u; --k) {
        const hp_spool_coil *c = &s->coils[k - 1u];
        double g = (double)c->geom_mm;
        double d = (double)c->deficit_mm;
        double r = g - d;
        if (!(r > 0.0) || !(g > 0.0))
            continue;
        if (rem <= r) {
            d_enc += g * (rem / r);
            rem = 0.0;
            break;
        }
        d_enc += g;
        rem -= r;
    }
    if (rem > 0.0)
        d_enc += rem / rho_init;
    return s->enc_mm + d_enc;
}

static inline double
hp_spool_preview_rest(const hp_spool_axis_state *s, double target_enc_mm,
                      double omr_now)
{
    if (!s || !isfinite(target_enc_mm) || !isfinite(omr_now)
        || !isfinite(s->enc_mm) || !isfinite(s->rest_mm) || !isfinite(s->rho_init))
        return NAN;
    if (!(s->flags & HP_SPOOL_FLAG_ACTIVE))
        return target_enc_mm;

    double omr = hp_spool_clamp_omr(omr_now);
    double rho_now = 1.0 - omr;
    double rho_init = s->rho_init > 1e-6 ? s->rho_init : 1.0;
    double d_enc = target_enc_mm - s->enc_mm;
    if (d_enc == 0.0)
        return s->rest_mm;
    if (d_enc < 0.0)
        return s->rest_mm + d_enc * rho_now;

    double rem = d_enc;
    double d_rest = 0.0;
    uint16_t count = s->count <= (uint16_t)HP_SPOOL_MAX_COILS
                         ? s->count
                         : (uint16_t)HP_SPOOL_MAX_COILS;
    for (uint16_t k = count; k > 0u; --k) {
        const hp_spool_coil *c = &s->coils[k - 1u];
        double g = (double)c->geom_mm;
        double d = (double)c->deficit_mm;
        double r = g - d;
        if (!(g > 0.0))
            continue;
        if (rem <= g) {
            d_rest += r * (rem / g);
            rem = 0.0;
            break;
        }
        d_rest += r;
        rem -= g;
    }
    if (rem > 0.0)
        d_rest += rem * rho_init;
    return s->rest_mm + d_rest;
}

static inline void
hp_spool_push_wind(hp_spool_axis_state *s, double add_geom, double omr_now)
{
    if (!s || !isfinite(add_geom) || !isfinite(omr_now) || !(add_geom > 0.0))
        return;
    if (s->count > (uint16_t)HP_SPOOL_MAX_COILS)
        s->count = (uint16_t)HP_SPOOL_MAX_COILS;
    double omr = hp_spool_clamp_omr(omr_now);
    double add_def = add_geom * omr;

    if (s->count > 0u) {
        uint16_t top = (uint16_t)(s->count - 1u);
        double top_omr = hp_spool_coil_omr(&s->coils[top]);
        if (fabs(top_omr - omr) <= HP_SPOOL_COIL_MERGE_TOL) {
            hp_spool_store_coil(&s->coils[top],
                                (double)s->coils[top].geom_mm + add_geom,
                                (double)s->coils[top].deficit_mm + add_def);
            return;
        }
    }

    if (s->count < (uint16_t)HP_SPOOL_MAX_COILS) {
        hp_spool_store_coil(&s->coils[s->count], add_geom, add_def);
        s->count++;
        return;
    }

    /*
     * Bounded overflow: compare all adjacent pairs (0,1)..(cap-2,cap-1) and
     * virtual top pair (cap-1, new), merging the earliest closest-rho pair.
     */
    const uint16_t cap = (uint16_t)HP_SPOOL_MAX_COILS;
    uint16_t best = 0u;
    double best_diff = INFINITY;
    double prev_omr = cap >= 1u ? hp_spool_coil_omr(&s->coils[0]) : 0.0;
    for (uint16_t k = 0u; k + 1u < cap; ++k) {
        double next_omr = hp_spool_coil_omr(&s->coils[k + 1u]);
        double diff = fabs(prev_omr - next_omr);
        if (diff < best_diff) {
            best_diff = diff;
            best = k;
        }
        prev_omr = next_omr;
    }
    if (cap >= 1u) {
        double top_diff = fabs(prev_omr - omr);
        if (top_diff < best_diff)
            best = (uint16_t)(cap - 1u);
    }

    if (best + 1u == cap) {
        hp_spool_store_coil(&s->coils[cap - 1u],
                            (double)s->coils[cap - 1u].geom_mm + add_geom,
                            (double)s->coils[cap - 1u].deficit_mm + add_def);
    } else {
        hp_spool_store_coil(
            &s->coils[best],
            (double)s->coils[best].geom_mm + (double)s->coils[best + 1u].geom_mm,
            (double)s->coils[best].deficit_mm + (double)s->coils[best + 1u].deficit_mm);
        for (uint16_t k = (uint16_t)(best + 1u); k + 1u < cap; ++k)
            s->coils[k] = s->coils[k + 1u];
        hp_spool_store_coil(&s->coils[cap - 1u], add_geom, add_def);
    }
}

static inline double
hp_spool_commit_rest(hp_spool_axis_state *s, double target_rest_mm,
                    double omr_now)
{
    if (!s || !isfinite(target_rest_mm) || !isfinite(omr_now))
        return NAN;
    if (!(s->flags & HP_SPOOL_FLAG_ACTIVE)) {
        s->enc_mm = target_rest_mm;
        s->rest_mm = target_rest_mm;
        s->count = 0u;
        return target_rest_mm;
    }

    double target_enc = hp_spool_preview_enc(s, target_rest_mm, omr_now);
    if (!isfinite(target_enc))
        return NAN;

    if (s->count > (uint16_t)HP_SPOOL_MAX_COILS)
        s->count = (uint16_t)HP_SPOOL_MAX_COILS;

    double d_rest = target_rest_mm - s->rest_mm;
    if (d_rest < 0.0) {
        double add_geom = s->enc_mm - target_enc;
        hp_spool_push_wind(s, add_geom, omr_now);
    } else if (d_rest > 0.0) {
        double rem = d_rest;
        while (rem > 0.0 && s->count > 0u) {
            uint16_t top = (uint16_t)(s->count - 1u);
            double g = (double)s->coils[top].geom_mm;
            double d = (double)s->coils[top].deficit_mm;
            double r = g - d;
            if (!(r > 0.0) || !(g > 0.0)) {
                s->count--;
                continue;
            }
            if (rem < r) {
                double frac = (r - rem) / r;
                hp_spool_store_coil(&s->coils[top], g * frac, d * frac);
                if (!(s->coils[top].geom_mm > (HP_SPOOL_COIL_SCALAR)0.0))
                    s->count--;
                rem = 0.0;
            } else {
                rem -= r;
                s->count--;
            }
        }
    }
    s->enc_mm = target_enc;
    s->rest_mm = target_rest_mm;
    return target_enc;
}

static inline double
hp_spool_commit_enc(hp_spool_axis_state *s, double target_enc_mm,
                   double omr_now)
{
    if (!s || !isfinite(target_enc_mm) || !isfinite(omr_now))
        return NAN;
    if (!(s->flags & HP_SPOOL_FLAG_ACTIVE)) {
        s->enc_mm = target_enc_mm;
        s->rest_mm = target_enc_mm;
        s->count = 0u;
        return target_enc_mm;
    }

    double target_rest = hp_spool_preview_rest(s, target_enc_mm, omr_now);
    if (!isfinite(target_rest))
        return NAN;

    if (s->count > (uint16_t)HP_SPOOL_MAX_COILS)
        s->count = (uint16_t)HP_SPOOL_MAX_COILS;

    double d_enc = target_enc_mm - s->enc_mm;
    if (d_enc < 0.0) {
        hp_spool_push_wind(s, -d_enc, omr_now);
    } else if (d_enc > 0.0) {
        double rem = d_enc;
        while (rem > 0.0 && s->count > 0u) {
            uint16_t top = (uint16_t)(s->count - 1u);
            double g = (double)s->coils[top].geom_mm;
            double d = (double)s->coils[top].deficit_mm;
            if (!(g > 0.0)) {
                s->count--;
                continue;
            }
            if (rem < g) {
                double frac = (g - rem) / g;
                hp_spool_store_coil(&s->coils[top], g * frac, d * frac);
                if (!(s->coils[top].geom_mm > (HP_SPOOL_COIL_SCALAR)0.0))
                    s->count--;
                rem = 0.0;
            } else {
                rem -= g;
                s->count--;
            }
        }
    }
    s->enc_mm = target_enc_mm;
    s->rest_mm = target_rest;
    return target_rest;
}
