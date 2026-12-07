#pragma once
#include "spool_history.h"

/*
 * Shared multi-axis history-dependent physics state and compact move transition.
 *
 * Designed as a value-copyable POD container so motion planners, firmware
 * lookahead rings (dual executed/planned horizons), interrupted-move rollback,
 * and future history-dependent phenomena (B1 sheave contact memory, L6/L7
 * line hysteresis/creep) share one lifecycle contract without heap allocation
 * or hidden mutation during speculative solver/Jacobian queries.
 *
 * Firmware-independent Physical-State Lifecycle Contract:
 *   Invariant: Software operations must never turn unknown physical history
 *   into known physical history.
 *
 *   1. Firmware startup: real firmware initializes storage history with
 *      HP_PHYSICS_FLAG_UNCERTAIN set (advisory, non-blocking). The default S6
 *      initial storage tension (0 N) is a reasonable assumption, not an
 *      observation of physical drum state.
 *   2. Speculative preview: hp_spool_preview_enc/rest must never mutate state.
 *   3. Committed motion: advance state using the actually executed trajectory
 *      and tension (even while payout compensation is disabled).
 *   4. Compensation toggle: toggling F0/F1 switches compensation output only;
 *      it must never wipe tracked winding history or clear uncertainty.
 *   5. Coordinate rebase & ordinary homing (G92 / G28 / homeall.g / Klipper
 *      home() / SET_KINEMATIC_POSITION): shifts encoder/rest coordinates via
 *      hp_physics_state_rebase_enc or hp_physics_state_rebase_rest while
 *      preserving all stored coils, material deficit (rest_mm - enc_mm), and
 *      any existing HP_PHYSICS_FLAG_UNCERTAIN.
 *   6. Parameter updates, motion reconciliation, checkpoint restoration &
 *      interruption: compatible or identical parameter updates (including G5
 *      home-span tension M666 T / winch_home_tension) preserve coils and
 *      uncertainty without invalidation; S6 initial storage tension (M666 Z /
 *      winch_initial_storage_tension), K/V/Q, S with V1, step-scale, or
 *      axis-count changes after accumulated motion preserve coils and mark
 *      HP_PHYSICS_FLAG_UNCERTAIN; endpoint reconciliation, checkpoint restoration
 *      from an older snapshot, and interruption never clear pre-existing
 *      HP_PHYSICS_FLAG_UNCERTAIN. Unknown storage history
 *      (HP_PHYSICS_FLAG_UNCERTAIN) is advisory and must never block torque
 *      mode, homing, calibration, or printing.
 *   7. Explicit physical storage init (ONLY M666 D1 / WINCH_RESET_SPOOL_HISTORY,
 *      under the documented physical precondition that the machine is at
 *      standstill and all drums hold uniform prewound material at the
 *      optional S6 M666 Z / winch_initial_storage_tension baseline, default 0 N):
 *      resets coil stacks to baseline and clears HP_PHYSICS_FLAG_UNCERTAIN.
 *      Users may also skip initialization, supply an estimate, or establish
 *      coils through controlled winding.
 */

#ifndef HP_PHYSICS_MAX_AXES
#define HP_PHYSICS_MAX_AXES 8u
#endif

enum {
    HP_PHYSICS_FLAG_SPOOL_HISTORY = (1u << 0),
    HP_PHYSICS_FLAG_UNCERTAIN     = (1u << 1),
    /* Reserved slots for future history-dependent physics packages:
     * HP_PHYSICS_FLAG_SHEAVE_CONTACT = (1u << 2), // B1
     * HP_PHYSICS_FLAG_LINE_CREEP     = (1u << 3), // L6/L7
     */
};

typedef struct hp_physics_state {
    uint32_t active_flags;
    uint32_t generation;
    uint16_t num_axes;
    uint16_t reserved;
    hp_spool_axis_state spool[HP_PHYSICS_MAX_AXES];
} hp_physics_state;

typedef struct hp_physics_move_transition {
    uint32_t active_flags;
    uint32_t generation;
    uint16_t num_axes;
    uint16_t valid;
    float winding_omr[HP_PHYSICS_MAX_AXES];
} hp_physics_move_transition;

static inline void
hp_physics_transition_clear(hp_physics_move_transition *tr)
{
    if (!tr)
        return;
    tr->active_flags = 0u;
    tr->generation = 0u;
    tr->num_axes = 0u;
    tr->valid = 0u;
    for (uint16_t i = 0u; i < (uint16_t)HP_PHYSICS_MAX_AXES; ++i)
        tr->winding_omr[i] = 0.0f;
}

static inline void
hp_physics_state_init_home(hp_physics_state *st, uint16_t num_axes,
                           uint32_t active_flags,
                           const double *omr_init_per_axis,
                           uint32_t generation)
{
    if (!st)
        return;
    uint16_t n = num_axes <= (uint16_t)HP_PHYSICS_MAX_AXES
                     ? num_axes
                     : (uint16_t)HP_PHYSICS_MAX_AXES;
    st->active_flags = active_flags;
    st->generation = generation;
    st->num_axes = n;
    st->reserved = 0u;
    int spool_active = (active_flags & HP_PHYSICS_FLAG_SPOOL_HISTORY) ? 1 : 0;
    int uncertain = (active_flags & HP_PHYSICS_FLAG_UNCERTAIN) ? 1 : 0;
    for (uint16_t i = 0u; i < (uint16_t)HP_PHYSICS_MAX_AXES; ++i) {
        double omr0 = (omr_init_per_axis && i < n) ? omr_init_per_axis[i] : 0.0;
        hp_spool_axis_init(&st->spool[i], omr0, (i < n && spool_active) ? 1 : 0);
        if (i < n && uncertain)
            hp_spool_mark_uncertain(&st->spool[i], 1);
    }
}

static inline void
hp_physics_state_set_spool_active(hp_physics_state *st, int spool_active)
{
    if (!st)
        return;
    if (spool_active)
        st->active_flags |= (uint32_t)HP_PHYSICS_FLAG_SPOOL_HISTORY;
    else
        st->active_flags &= ~(uint32_t)HP_PHYSICS_FLAG_SPOOL_HISTORY;
    for (uint16_t i = 0u; i < st->num_axes && i < (uint16_t)HP_PHYSICS_MAX_AXES; ++i) {
        if (spool_active)
            st->spool[i].flags |= (uint16_t)HP_SPOOL_FLAG_ACTIVE;
        else
            st->spool[i].flags &= (uint16_t)~HP_SPOOL_FLAG_ACTIVE;
    }
}

static inline void
hp_physics_state_set_uncertain(hp_physics_state *st, int uncertain)
{
    if (!st)
        return;
    if (uncertain)
        st->active_flags |= (uint32_t)HP_PHYSICS_FLAG_UNCERTAIN;
    else
        st->active_flags &= ~(uint32_t)HP_PHYSICS_FLAG_UNCERTAIN;
    for (uint16_t i = 0u; i < st->num_axes && i < (uint16_t)HP_PHYSICS_MAX_AXES; ++i)
        hp_spool_mark_uncertain(&st->spool[i], uncertain);
}

static inline int
hp_physics_state_rebase_axes(hp_physics_state *st, const double *new_values,
                             int by_rest)
{
    if (!st || !new_values)
        return 0;
    uint16_t n = st->num_axes <= (uint16_t)HP_PHYSICS_MAX_AXES
                     ? st->num_axes
                     : (uint16_t)HP_PHYSICS_MAX_AXES;
    for (uint16_t i = 0u; i < n; ++i) {
        double next_v = new_values[i];
        double base = by_rest ? st->spool[i].rest_mm : st->spool[i].enc_mm;
        double other = by_rest ? st->spool[i].enc_mm : st->spool[i].rest_mm;
        double delta = next_v - base;
        if (!isfinite(next_v) || !isfinite(base) || !isfinite(other)
            || !isfinite(delta) || !isfinite(other + delta))
            return 0;
    }
    for (uint16_t i = 0u; i < n; ++i) {
        if (by_rest)
            (void)hp_spool_rebase_rest(&st->spool[i], new_values[i]);
        else
            (void)hp_spool_rebase_enc(&st->spool[i], new_values[i]);
    }
    return 1;
}

static inline int
hp_physics_state_rebase_enc(hp_physics_state *st, const double *new_enc_mm)
{
    return hp_physics_state_rebase_axes(st, new_enc_mm, 0);
}

static inline int
hp_physics_state_rebase_rest(hp_physics_state *st, const double *new_rest_mm)
{
    return hp_physics_state_rebase_axes(st, new_rest_mm, 1);
}

static inline int
hp_physics_state_commit_axes(hp_physics_state *st, const double *targets,
                             const hp_physics_move_transition *tr, int by_enc)
{
    if (!st || !targets || !tr || !tr->valid)
        return 0;
    if (tr->generation != st->generation)
        return 0;
    uint16_t n = st->num_axes < tr->num_axes ? st->num_axes : tr->num_axes;
    if (n > (uint16_t)HP_PHYSICS_MAX_AXES)
        n = (uint16_t)HP_PHYSICS_MAX_AXES;
    if (!(tr->active_flags & (uint32_t)HP_PHYSICS_FLAG_SPOOL_HISTORY)
        || !(st->active_flags & (uint32_t)HP_PHYSICS_FLAG_SPOOL_HISTORY)) {
        for (uint16_t i = 0u; i < n; ++i) {
            if (!isfinite(targets[i]))
                return 0;
        }
        int moved = 0;
        for (uint16_t i = 0u; i < n; ++i) {
            double prev = by_enc ? st->spool[i].enc_mm : st->spool[i].rest_mm;
            if (!isfinite(prev) || fabs(targets[i] - prev) > 0.0) {
                moved = 1;
                st->spool[i].count = 0u;
            }
            st->spool[i].enc_mm = targets[i];
            st->spool[i].rest_mm = targets[i];
        }
        if (moved || (tr->active_flags & (uint32_t)HP_PHYSICS_FLAG_UNCERTAIN))
            hp_physics_state_set_uncertain(st, 1);
        return 1;
    }
    for (uint16_t i = 0u; i < n; ++i) {
        if (!isfinite(targets[i]) || !isfinite((double)tr->winding_omr[i]))
            return 0;
    }
    for (uint16_t i = 0u; i < n; ++i) {
        if (by_enc)
            (void)hp_spool_commit_enc(&st->spool[i], targets[i],
                                      (double)tr->winding_omr[i]);
        else
            (void)hp_spool_commit_rest(&st->spool[i], targets[i],
                                       (double)tr->winding_omr[i]);
    }
    if (tr->active_flags & (uint32_t)HP_PHYSICS_FLAG_UNCERTAIN)
        hp_physics_state_set_uncertain(st, 1);
    return 1;
}

static inline int
hp_physics_state_commit_enc(hp_physics_state *st, const double *enc_mm,
                            const hp_physics_move_transition *tr)
{
    return hp_physics_state_commit_axes(st, enc_mm, tr, 1);
}

static inline int
hp_physics_state_commit_rest(hp_physics_state *st, const double *rest_mm,
                             const hp_physics_move_transition *tr)
{
    return hp_physics_state_commit_axes(st, rest_mm, tr, 0);
}
