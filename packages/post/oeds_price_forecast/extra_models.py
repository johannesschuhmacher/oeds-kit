# SPDX-FileCopyrightText: Johannes Schuhmacher
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Further base models of the day-ahead forecast besides LEAR, see
PriceForecastConfig.extra_models.

- `chakra_level`: ChakraTS-OS-10M (YHat Labs), a zero-shot time-series
  foundation model, on the hourly SDAC with the load forecast, weekday, holiday
  and EXAA as known covariates. Its weights are under the Chakra Non-Commercial
  Model License 1.0; Johannes Schuhmacher accepted it on 20 Dec 2026 for the
  Energy Arena (a competition under that license). Built with ChakraTS-OS by
  YHat Labs.
- `mlp_boa_level`: Bernstein Online Aggregation (BOA) of ten small networks with
  a linear skip connection (El Mahtout and Ziel 2026, arXiv:2601.02856), each
  retrained every day. Its networks and weights are kept between runs as a
  state (bytes) that the caller stores.

Both return the hourly SDAC level of the target day on its UTC hours.
"""

from __future__ import annotations

import io
import time
from datetime import date, timedelta

import numpy as np
import pandas as pd

from oeds_price_forecast.model import BERLIN_TZ, _as_utc_series
from oeds_price_forecast.upstream import _easter_sunday


def is_holiday_de(day: date) -> bool:
    """German national holidays plus 24 and 31 December (the list of the backtests)."""
    easter = _easter_sunday(day.year)
    fixed = {date(day.year, month, d) for month, d in ((1, 1), (5, 1), (10, 3), (12, 24), (12, 25), (12, 26), (12, 31))}
    return day in fixed | {easter + timedelta(days=offset) for offset in (-2, 1, 39, 50)}


def _hourly(series: pd.Series | None, hours: pd.DatetimeIndex) -> pd.Series:
    clean = _as_utc_series(series, "value")
    if clean.empty:
        return pd.Series(np.nan, index=hours)
    return clean.groupby(clean.index.floor("h")).mean().reindex(hours)


def _day_hours(target_date: date) -> pd.DatetimeIndex:
    start = pd.Timestamp(target_date).tz_localize(BERLIN_TZ)
    return pd.date_range(start, start + pd.DateOffset(days=1), freq="h", inclusive="left").tz_convert("UTC")


# ChakraTS ---------------------------------------------------------------------

CHAKRA_CONTEXT_HOURS = 8192


def chakra_level(
    price: pd.Series,
    exaa: pd.Series,
    covariates: pd.DataFrame | None,
    target_date: date,
) -> pd.Series:
    """Median of ChakraTS-OS-10M for every UTC hour of the target day.

    History: the hourly SDAC of the CHAKRA_CONTEXT_HOURS hours before the target
    day (missing hours stay NaN, the model reads them as missing). Known
    covariates over history and target day: load forecast, weekday and holiday
    (as categories) and the EXAA. Setup of the backtest (variant `ce`).
    """
    from yhatmodels import ChakraTS

    target_hours = _day_hours(target_date)
    hours = pd.date_range(
        target_hours[0] - pd.Timedelta(hours=CHAKRA_CONTEXT_HOURS), target_hours[-1], freq="h"
    )
    load = covariates["load_mw"] if covariates is not None and "load_mw" in covariates.columns else None
    sdac = _hourly(price, hours)
    ex = _hourly(exaa, hours)
    if ex.reindex(target_hours).isna().any():
        raise ValueError("EXAA of the target day is incomplete")
    local_days = hours.tz_convert(BERLIN_TZ).date
    known = {
        "load": _hourly(load, hours).interpolate(limit=6).to_numpy(dtype=float),
        "dow": [str(day.weekday()) for day in local_days],
        "hol": ["1" if is_holiday_de(day) else "0" for day in local_days],
        "exaa": ex.to_numpy(dtype=float),
    }
    history = sdac[hours < target_hours[0]].to_numpy(dtype=float)
    # accept_license: Johannes Schuhmacher's acceptance of 20 Dec 2026 (module docstring).
    model = ChakraTS.from_pretrained("ChakraTS-OS-10M", device="cpu", accept_license=True)
    forecast = np.asarray(model.forecast(history, h=len(target_hours), level=[50, 95], preset="pro", known=known))
    # Columns: 2.5, 25, 50, 75 and 97.5 % quantiles.
    return pd.Series(forecast[:, 2], index=target_hours)


# MLP with linear skip connection + BOA -------------------------------------------

# The ten networks of the BOA, chosen by forward selection on the validation
# period Dec 2021 - Nov 2023 out of 200 random-search trials ("flin": full linear
# skip connection, "rlin": per-hour skip; the number seeds the hyperparameters and
# the weights, see _mlp_params). The online learning runs from MLP_BOA_START.
MLP_BOA_EXPERTS = (
    ("flin", 44), ("rlin", 88), ("flin", 71), ("flin", 84), ("flin", 15),
    ("rlin", 75), ("flin", 66), ("rlin", 78), ("flin", 57), ("flin", 58),
)  # fmt: skip
MLP_BOA_START = date(2021, 12, 1)
_N_HOURLY = 7  # inputs per hour, see _mlp_inputs
_EPOCHS_INIT, _EPOCHS_UPDATE, _BATCH = 60, 10, 32
_CLIP = 10.0  # standardized inputs are clipped to +-_CLIP


def _mlp_params(kind: str, seed: int) -> dict:
    """Hyperparameters of a trial, drawn from the paper's search space (Table 4;
    lower bound of the update window raised from 1 to 14 days)."""
    rng = np.random.default_rng([0 if kind == "rlin" else 1, seed])

    def log_uniform(low: float, high: float) -> float:
        return float(np.exp(rng.uniform(np.log(low), np.log(high))))

    return {
        "lr_init": log_uniform(1e-5, 1e-2), "lr_up": log_uniform(1e-4, 1e-2),
        "d_init": int(rng.integers(30, 731)), "d_up": int(rng.integers(14, 366)),
        "l1_init": log_uniform(1e-5, 1e-2), "l1_up": log_uniform(1e-4, 1e-2),
        "l2_init": log_uniform(1e-5, 1e-2), "l2_up": log_uniform(1e-4, 1e-2),
        "n_hidden": int(rng.integers(1, 129)),
    }  # fmt: skip


def mlp_boa_first_input_day(state_day: date | None) -> date:
    """First day whose prices and covariates the next run of mlp_boa_level needs."""
    params = [_mlp_params(kind, seed) for kind, seed in MLP_BOA_EXPERTS]
    if state_day is None:
        return MLP_BOA_START - timedelta(days=max(p["d_init"] for p in params) + 7)
    return state_day - timedelta(days=max(p["d_up"] for p in params) + 7)


def _mlp_inputs(
    price: pd.Series,
    exaa: pd.Series,
    covariates: pd.DataFrame | None,
    first_day: date,
    target_date: date,
) -> tuple[list[date], np.ndarray, np.ndarray]:
    """Inputs X (days x 24 * 7 + 5) and SDAC Y (days x 24) per local day from
    `first_day` to the target day, on 24 local clock hours: the hour missing on
    the spring clock change is the mean of its neighbours, the doubled autumn
    hour the mean of both.

    Inputs of day D: per hour SDAC of D-1, D-2 and D-7, load forecast of D, solar
    and wind forecast of D-1 (those of D come in the evening before D), EXAA of
    D; per day SDAC of D-1 at 23:00, Monday, Saturday, Sunday and holiday flags.
    """
    start = pd.Timestamp(first_day).tz_localize(BERLIN_TZ).tz_convert("UTC")
    hours = pd.date_range(start, _day_hours(target_date)[-1], freq="h")

    def column(name: str) -> pd.Series | None:
        return covariates[name] if covariates is not None and name in covariates.columns else None

    frame = pd.DataFrame(
        {
            "sdac": _hourly(price, hours),
            "exaa": _hourly(exaa, hours),
            "load": _hourly(column("load_mw"), hours),
            "solar": _hourly(column("solar_forecast_mw"), hours),
            "wind": _hourly(column("wind_forecast_mw"), hours),
        }
    ).interpolate(limit=3, limit_area="inside")
    local = hours.tz_convert(BERLIN_TZ)
    frame["day"], frame["slot"] = local.date, local.hour
    days = [first_day + timedelta(days=i) for i in range((target_date - first_day).days + 1)]
    slots = {}
    for name in ("sdac", "exaa", "load", "solar", "wind"):
        table = frame.pivot_table(index="day", columns="slot", values=name, aggfunc="mean", dropna=False)
        table = table.reindex(index=days, columns=range(24))
        spring = table[2].isna() & table[1].notna() & table[3].notna()
        table.loc[spring, 2] = (table.loc[spring, 1] + table.loc[spring, 3]) / 2
        slots[name] = table.to_numpy(dtype=float)

    def lag(values: np.ndarray, k: int) -> np.ndarray:
        out = np.full_like(values, np.nan)
        out[k:] = values[:-k]
        return out

    sdac = slots["sdac"]
    hourly = np.stack(
        [lag(sdac, 1), lag(sdac, 2), lag(sdac, 7), slots["load"], lag(slots["solar"], 1), lag(slots["wind"], 1), slots["exaa"]],
        axis=2,
    )
    weekday = np.array([day.weekday() for day in days])
    daily = np.column_stack(
        [lag(sdac, 1)[:, 23], weekday == 0, weekday == 5, weekday == 6, [is_holiday_de(day) for day in days]]
    )
    return days, np.concatenate([hourly.reshape(len(days), -1), daily.astype(float)], axis=1), sdac


def _mlp_net(kind: str, n_in: int, n_hidden: int):
    """Network of El Mahtout and Ziel: linear skip connection + one hidden layer
    (LeakyReLU 0.01), 24 outputs. "rlin": the skip of hour h only reads the inputs
    of hour h and the daily ones; "flin": all inputs."""
    import torch
    from torch import nn

    class Net(nn.Module):
        def __init__(self):
            super().__init__()
            self.hidden = nn.Linear(n_in, n_hidden)
            self.out = nn.Linear(n_hidden, 24)
            if kind == "rlin":
                bound = _N_HOURLY**-0.5  # random init like nn.Linear
                self.skip_h = nn.Parameter(torch.empty(24, _N_HOURLY).uniform_(-bound, bound))
                self.skip_c = nn.Linear(n_in - 24 * _N_HOURLY, 24, bias=False)
            else:
                self.skip = nn.Linear(n_in, 24, bias=False)
            self.act = nn.LeakyReLU(0.01)

        def forward(self, x):
            y = self.out(self.act(self.hidden(x)))
            if kind == "rlin":
                per_hour = x[:, : 24 * _N_HOURLY].reshape(-1, 24, _N_HOURLY)
                return y + (per_hour * self.skip_h).sum(2) + self.skip_c(x[:, 24 * _N_HOURLY :])
            return y + self.skip(x)

        def output_weights(self):
            if kind == "rlin":
                return [self.out.weight, self.skip_h, self.skip_c.weight]
            return [self.out.weight, self.skip.weight]

    return Net()


def _mlp_fit(net, generator, X, Y, rows, epochs, lr, l1, l2):
    """Train on the days `rows` (warm start from the current weights) and return
    the standardization of that window. Loss: L1 + l1 * squared weights + l2 *
    absolute output-layer weights (paper eq. 5), Adam with a fresh state, batch 32."""
    import torch

    rows = rows[~(np.isnan(X[rows]).any(axis=1) | np.isnan(Y[rows]).any(axis=1))]
    x_mean, x_std = X[rows].mean(0), X[rows].std(0)
    # Floor of 10 % of the variable's mean std over the 24 hours: solar at 19:00 just
    # after a clock change has a std of ~0 in a winter window (not in the paper).
    per_hour = x_std[: 24 * _N_HOURLY].reshape(24, _N_HOURLY)
    x_std[: 24 * _N_HOURLY] = np.maximum(per_hour, 0.1 * per_hour.mean(0)).ravel()
    x_std[x_std < 1e-6] = 1.0
    y_mean, y_std = Y[rows].mean(0), Y[rows].std(0)
    y_std[y_std < 1e-6] = 1.0
    x = torch.tensor(np.clip((X[rows] - x_mean) / x_std, -_CLIP, _CLIP), dtype=torch.float32)
    y = torch.tensor((Y[rows] - y_mean) / y_std, dtype=torch.float32)
    optimizer = torch.optim.Adam(net.parameters(), lr=lr)
    weights = [p for name, p in net.named_parameters() if not name.endswith("bias")]
    for _ in range(epochs):
        order = torch.randperm(len(rows), generator=generator)
        for first in range(0, len(rows), _BATCH):
            batch = order[first : first + _BATCH]
            loss = (net(x[batch]) - y[batch]).abs().mean()
            loss = loss + l1 * sum((w**2).sum() for w in weights)
            loss = loss + l2 * sum(w.abs().sum() for w in net.output_weights())
            optimizer.zero_grad()
            loss.backward()
            optimizer.step()
    return x_mean, x_std, y_mean, y_std


def _mlp_predict(net, stats, x_row: np.ndarray) -> np.ndarray:
    import torch

    x_mean, x_std, y_mean, y_std = stats
    x = np.clip(np.nan_to_num((x_row - x_mean) / x_std), -_CLIP, _CLIP)  # a missing input is the window mean
    with torch.no_grad():
        z = net(torch.tensor(x[None], dtype=torch.float32)).numpy()[0]
    return y_mean + y_std * z


def _boa_update(boa: dict, forecasts: np.ndarray, actual: np.ndarray) -> None:
    """One step of the fully adaptive BOA (Wintenberger 2017, Berrisch and Ziel
    2023) with absolute loss, per hour. forecasts (experts x 24), actual (24)."""
    weights, w0 = boa["w"], boa["w0"]
    combined = (weights * forecasts).sum(0)
    regret = np.sign(combined - actual) * (forecasts - combined)
    boa["E"] = np.maximum(boa["E"], np.abs(regret))
    boa["V"] = boa["V"] + regret**2
    with np.errstate(divide="ignore", invalid="ignore"):
        eta = np.minimum(np.sqrt(-np.log(w0) / boa["V"]), 1 / (2 * boa["E"]))
    eta = np.nan_to_num(eta, nan=0.0, posinf=1e6)
    boa["R"] = boa["R"] + 0.5 * (regret * (1 + eta * regret) + boa["E"] * (2 * boa["eta"] * regret > 1))
    boa["eta"] = eta
    log_w = np.log(w0 * eta + 1e-300) - eta * boa["R"]
    log_w -= log_w.max(0)
    weights = np.exp(log_w)
    boa["w"] = weights / weights.sum(0)


def mlp_boa_level(
    state: bytes | None,
    price: pd.Series,
    exaa: pd.Series,
    covariates: pd.DataFrame | None,
    target_date: date,
    deadline: float,
) -> tuple[pd.Series | None, bytes | None]:
    """BOA forecast of the ten networks for every UTC hour of the target day, and
    the new state.

    The state holds the networks as trained for its day D_s (on days up to
    D_s - 1) and the BOA weights after the SDAC of D_s - 1. Each later day d up
    to the target day: forecast d, update the BOA with the SDAC of d, retrain
    each network (warm start, 10 epochs) on its last d_up days up to d. Without a
    state everything starts on MLP_BOA_START with 60 epochs on the d_init days
    before (about an hour of CPU, see mlp_boa_first_input_day for the history it
    needs). When `deadline` (time.monotonic()) passes before the target day is
    reached, returns no level and the state as far as it got.
    """
    import torch

    torch.set_num_threads(1)
    if state is None:
        first_day = mlp_boa_first_input_day(None)
    else:
        saved = torch.load(io.BytesIO(state), weights_only=False)
        if saved["day"] > target_date:
            raise ValueError(f"the state is already at {saved['day']}, after the target day")
        first_day = mlp_boa_first_input_day(saved["day"])
    days, X, Y = _mlp_inputs(price, exaa, covariates, first_day, target_date)
    index = {day: i for i, day in enumerate(days)}

    nets, generators = [], []
    params = [_mlp_params(kind, seed) for kind, seed in MLP_BOA_EXPERTS]
    for (kind, seed), p in zip(MLP_BOA_EXPERTS, params):
        torch.manual_seed(seed)
        nets.append(_mlp_net(kind, X.shape[1], p["n_hidden"]))
        generators.append(torch.Generator().manual_seed(seed))
    if state is None:
        start = index[MLP_BOA_START]
        stats = [
            _mlp_fit(net, gen, X, Y, np.arange(start - p["d_init"], start), _EPOCHS_INIT, p["lr_init"], p["l1_init"], p["l2_init"])
            for net, gen, p in zip(nets, generators, params)
        ]
        k = len(MLP_BOA_EXPERTS)
        boa = {"w0": np.full((k, 24), 1.0 / k), "R": np.zeros((k, 24)), "V": np.zeros((k, 24)), "E": np.zeros((k, 24)), "eta": np.zeros((k, 24))}
        boa["w"] = boa["w0"].copy()
        day = MLP_BOA_START
    else:
        for net, gen, saved_net, saved_gen in zip(nets, generators, saved["nets"], saved["generators"]):
            net.load_state_dict(saved_net)
            gen.set_state(saved_gen)
        stats, boa, day = saved["stats"], saved["boa"], saved["day"]

    def pack() -> bytes:
        buffer = io.BytesIO()
        torch.save(
            {"day": day, "nets": [net.state_dict() for net in nets], "generators": [gen.get_state() for gen in generators], "stats": stats, "boa": boa},
            buffer,
        )
        return buffer.getvalue()

    while day < target_date:
        if time.monotonic() > deadline:
            return None, pack()
        t = index[day]
        forecasts = np.array([_mlp_predict(net, s, X[t]) for net, s in zip(nets, stats)])
        if not np.isnan(Y[t]).any():
            _boa_update(boa, forecasts, Y[t])
        stats = [
            _mlp_fit(net, gen, X, Y, np.arange(t + 1 - p["d_up"], t + 1), _EPOCHS_UPDATE, p["lr_up"], p["l1_up"], p["l2_up"])
            for net, gen, p in zip(nets, generators, params)
        ]
        day += timedelta(days=1)

    t = index[target_date]
    forecasts = np.array([_mlp_predict(net, s, X[t]) for net, s in zip(nets, stats)])
    combined = (boa["w"] * forecasts).sum(0)
    target_hours = _day_hours(target_date)
    return pd.Series(combined[target_hours.tz_convert(BERLIN_TZ).hour], index=target_hours), pack()
