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
 */

#ifndef HP_PHYSICS_MAX_AXES
#define HP_PHYSICS_MAX_AXES 8u
#endif

enum {
    HP_PHYSICS_FLAG_SPOOL_HISTORY = (1u << 0),
    /* Reserved slots for future history-dependent physics packages:
     * HP_PHYSICS_FLAG_SHEAVE_CONTACT = (1u << 1), // B1
     * HP_PHYSICS_FLAG_LINE_CREEP     = (1u << 2), // L6/L7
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
    for (uint16_t i = 0u; i < (uint16_t)HP_PHYSICS_MAX_AXES; ++i) {
        double omr0 = (omr_init_per_axis && i < n) ? omr_init_per_axis[i] : 0.0;
        hp_spool_axis_init(&st->spool[i], omr0, (i < n && spool_active) ? 1 : 0);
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

static inline int
hp_physics_state_commit_axes(hp_physics_state *st, const double *targets,
                             const hp_physics_move_transition *tr, int by_enc)
{
    if (!st || !targets || !tr || !tr->valid)
        return 0;
    if (tr->generation != st->generation)
        return 0;
    if (!(tr->active_flags & (uint32_t)HP_PHYSICS_FLAG_SPOOL_HISTORY)
        || !(st->active_flags & (uint32_t)HP_PHYSICS_FLAG_SPOOL_HISTORY))
        return 1;
    uint16_t n = st->num_axes < tr->num_axes ? st->num_axes : tr->num_axes;
    if (n > (uint16_t)HP_PHYSICS_MAX_AXES)
        n = (uint16_t)HP_PHYSICS_MAX_AXES;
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
