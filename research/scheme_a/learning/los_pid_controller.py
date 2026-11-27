"""Observation-only LOS guidance with surge PI and yaw-rate PID."""
from __future__ import annotations

import math

import numpy as np

from fusion_controller import wrap_angle
from usv_rl.observation import apply_thrust_limits


class LosPidController:
    def __init__(
        self, path_xypsi: np.ndarray, profile_rows: np.ndarray, cruise_speed: float | None,
        *, d_thruster: float, dt: float, thrust_limit: float, thrust_rate: float,
        lookahead_m: float = 0.8, k_psi: float = 1.5, r_d_max: float = 0.65,
        k_u: float = 22.0, k_iu: float = 11.0, k_r: float = 7.0, k_ilos: float = 0.5,
        k_ir: float = 2.0, k_dr: float = 0.15,
    ):
        xy = np.asarray(path_xypsi, dtype=float)[:, :2]
        delta = np.diff(xy, axis=0)
        lengths = np.hypot(delta[:, 0], delta[:, 1])
        valid = lengths > 0.0
        if not valid.any() or lookahead_m <= 0.0 or d_thruster <= 0.0:
            raise ValueError("LOS requires a nonzero path, lookahead, and thruster lever arm")
        self._starts = xy[:-1][valid]
        self._delta = delta[valid]
        self._length = lengths[valid]
        self._s = np.r_[0.0, np.cumsum(self._length)]
        self._profile_start = profile_rows[:-1, 0][valid]
        self._profile_end = profile_rows[1:, 0][valid]
        self.cruise_speed = cruise_speed
        self.d_thruster, self.dt = d_thruster, dt
        self.thrust_limit, self.thrust_rate = thrust_limit, thrust_rate
        self.lookahead_m, self.k_psi, self.r_d_max = lookahead_m, k_psi, r_d_max
        self.k_u, self.k_iu = k_u, k_iu
        self.k_r, self.k_ir, self.k_dr, self.k_ilos = k_r, k_ir, k_dr, k_ilos
        self.s_proj = self.int_e_u = self.int_e_r = 0.0
        self._segment = 0
        self._prev_e_r = None

    def step(self, x_obs: np.ndarray, u_held: np.ndarray) -> np.ndarray:
        """Return raw thrust for the next hold; use the held thrust for anti-windup."""
        x, y, psi, u, _, r = x_obs
        start = self._segment
        dx, dy = self._delta[start:].T
        x_err, y_err = (x_obs[:2] - self._starts[start:]).T
        length = self._length[start:]
        fractions = np.clip((x_err * dx + y_err * dy) / (length * length), 0.0, 1.0)
        fractions[0] = max(fractions[0], (self.s_proj - self._s[start]) / length[0])
        nearest = int(np.argmin((x_err - fractions * dx) ** 2 + (y_err - fractions * dy) ** 2))
        segment = self._segment = start + nearest
        fraction = fractions[nearest]
        self.s_proj = float(self._s[segment] + fraction * length[nearest])
        cte = (dx[nearest] * y_err[nearest] - dy[nearest] * x_err[nearest]) / length[nearest]

        s_la = min(self.s_proj + self.lookahead_m, self._s[-1])
        la = min(int(np.searchsorted(self._s, s_la, side="right")) - 1, len(self._length) - 1)
        xy_la = self._starts[la] + self._delta[la] * ((s_la - self._s[la]) / self._length[la])
        lx, ly = xy_la - (x, y)
        if lx == 0.0 and ly == 0.0:
            lx, ly = self._delta[la]
        c, s = math.cos(psi), math.sin(psi)
        ahead, lateral = c * lx + s * ly, c * ly - s * lx
        correction = math.atan(self.k_ilos * cte)
        if ahead < 0.0 and lateral == 0.0:
            # At the aft bearing, choose the signed representative using the odd CTE.
            bearing = math.copysign(math.pi, correction) if correction else 0.0
        else:
            bearing = math.atan2(lateral, ahead)
        e_psi = wrap_angle(bearing - correction)
        r_desired = min(max(self.k_psi * e_psi, -self.r_d_max), self.r_d_max)
        speed = self.cruise_speed
        if speed is None:
            speed = self._profile_start[segment] + fraction * (
                self._profile_end[segment] - self._profile_start[segment]
            )
        e_u, e_r = speed - u, r_desired - r
        d_e_r = 0.0 if self._prev_e_r is None else (e_r - self._prev_e_r) / self.dt
        self._prev_e_r = e_r

        # Bound each integral in wrench units and freeze it when the reachable
        # actuator wrench cannot follow a request in the error direction.
        force_limit = 2.0 * self.thrust_limit
        moment_limit = force_limit * self.d_thruster
        i_force = min(max(self.int_e_u + self.dt * self.k_iu * e_u, -force_limit), force_limit)
        i_moment = min(max(self.int_e_r + self.dt * self.k_ir * e_r, -moment_limit), moment_limit)
        force = self.k_u * e_u
        moment = self.k_r * e_r + self.k_dr * d_e_r
        raw = self._allocate(force + i_force, moment + i_moment)
        reachable, _ = apply_thrust_limits(u_held, raw, self.thrust_limit, self.thrust_rate, self.dt)
        deficit = raw - reachable
        # Ignore rounding introduced when reconstructing the same reachable command.
        if (deficit[0] + deficit[1]) * e_u <= 1e-12:
            self.int_e_u = i_force
        if (deficit[1] - deficit[0]) * e_r <= 1e-12:
            self.int_e_r = i_moment
        return self._allocate(force + self.int_e_u, moment + self.int_e_r)

    def _allocate(self, force: float, moment: float) -> np.ndarray:
        diff = moment / self.d_thruster
        return np.array([0.5 * (force - diff), 0.5 * (force + diff)])
