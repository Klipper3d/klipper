#pragma once
#include <stddef.h>
#include <math.h>

// Ordered contacts on one rope, traversed from drum toward the termination.
// requested_drop is positive pulling in. At a held contact it must be
// supplied from an observed or independently modeled state. grip_ratio is
// exp(mu * wrap), >= 1. A carrying segment contributes once to the mover.
typedef struct hp_sheave_contact {
    double requested_drop;
    double grip_ratio;
    int carrying_after;
} hp_sheave_contact;

typedef struct hp_sheave_route {
    int carrying_before;
    size_t count;
    const hp_sheave_contact *contacts;
} hp_sheave_route;

// A zero-contact route selects the original uniform-tension model.
static inline int hp_valid_sheave_route(hp_sheave_route route, double reeving)
{
    if (!route.count) return 1;
    if (!route.contacts || (route.carrying_before != 0 && route.carrying_before != 1)) return 0;
    size_t carrying = route.carrying_before;
    for (size_t i = 0; i < route.count; ++i) {
        hp_sheave_contact c = route.contacts[i];
        if (!isfinite(c.requested_drop) || !isfinite(c.grip_ratio) || c.grip_ratio < 1.
            || (c.carrying_after != 0 && c.carrying_after != 1)) return 0;
        carrying += c.carrying_after;
    }
    return carrying > 0 && carrying == reeving;
}

static inline double hp_distal_tension(double t, hp_sheave_contact wheel)
{
    const double trial = t - wheel.requested_drop;
    if (wheel.requested_drop > 0) {
        const double lower = t / wheel.grip_ratio;
        return trial > lower ? trial : lower;
    }
    const double upper = t * wheel.grip_ratio;
    return trial < upper ? trial : upper;
}

static inline double hp_rope_pull(double proximal, int carrying_before,
                                  const hp_sheave_contact *contacts, size_t count)
{
    double pull = carrying_before ? proximal : 0.;
    for (size_t i = 0; i < count; ++i) {
        proximal = hp_distal_tension(proximal, contacts[i]);
        if (contacts[i].carrying_after) pull += proximal;
    }
    return pull;
}

// Invert the sum of monotone carrying tensions. Every strand is within the
// sum of the contact drop magnitudes of the proximal tension, even at slip.
static inline double hp_proximal_tension(double pull, int carrying_before,
                                         const hp_sheave_contact *contacts, size_t count)
{
    if (pull <= 0.) return 0.;
    double width = 0.;
    size_t carrying = carrying_before ? 1 : 0;
    for (size_t i = 0; i < count; ++i) {
        double d = contacts[i].requested_drop;
        width += d < 0. ? -d : d;
        carrying += contacts[i].carrying_after ? 1 : 0;
    }
    // Caller validates the route has at least one carrying segment.
    double mean = pull / carrying;
    double lo = mean > width ? mean - width : 0.;
    double hi = mean + width;
    for (int i = 0; i < 48 && hi > lo; ++i) {
        double mid = lo + (hi - lo) * .5;
        if (mid == hi || mid == lo) break;
        if (hp_rope_pull(mid, carrying_before, contacts, count) < pull) lo = mid;
        else hi = mid;
    }
    return lo + (hi - lo) * .5;
}
