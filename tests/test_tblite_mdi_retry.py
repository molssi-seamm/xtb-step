# -*- coding: utf-8 -*-

"""The tblite MDI engine retries an SCF that does not converge, and gives up with
None (NaN to the driver) rather than ending the engine (science, 2026-10-20: one
Li+ dimer point stopped whole Dimer Builder jobs)."""

import importlib.util
from pathlib import Path

import numpy as np
import pytest

ENGINE = Path(__file__).parents[1] / "xtb_step" / "data" / "tblite_mdi.py"


@pytest.fixture(scope="module")
def engine():
    spec = importlib.util.spec_from_file_location("tblite_mdi", ENGINE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeCalc:
    """Fails the first ``n_fail`` SCFs; records the settings of each attempt."""

    def __init__(self, n_fail):
        self.n_fail = n_fail
        self.settings = {"max-iter": 250, "mixer-damping": 0.4, "guess": 0}
        self.attempts = []

    def set(self, name, value):
        self.settings[name] = value

    def singlepoint(self, res=None, copy=True):
        self.attempts.append((res is not None, dict(self.settings)))
        if len(self.attempts) <= self.n_fail:
            raise RuntimeError("SCF not converged in 250 cycles")
        return {"energy": -1.0}


def test_converged_first_time(engine):
    calc = FakeCalc(0)
    assert engine.singlepoint(calc, "previous") == {"energy": -1.0}
    assert len(calc.attempts) == 1
    assert calc.attempts[0][0] is True  # warm start from the previous result


def test_retried_from_a_fresh_start(engine):
    calc = FakeCalc(2)
    assert engine.singlepoint(calc, "previous") == {"energy": -1.0}
    # warm start, then fresh starts with the retry settings
    assert [warm for warm, _ in calc.attempts] == [True, False, False]
    assert calc.attempts[2][1] == {"max-iter": 1000, "mixer-damping": 0.1, "guess": 0}
    # the defaults are restored for the next geometry
    assert calc.settings == {"max-iter": 250, "mixer-damping": 0.4, "guess": 0}


def test_gives_up_with_none(engine):
    calc = FakeCalc(100)
    assert engine.singlepoint(calc, None) is None
    assert len(calc.attempts) == 1 + len(engine.RETRIES)
    assert calc.settings == {"max-iter": 250, "mixer-damping": 0.4, "guess": 0}


# --------------------------------------------------------------------------
# The finite-difference Hessian in the engine (<FD_HESSIAN, 2026-12-21)
# --------------------------------------------------------------------------
class HarmonicResult(dict):
    def get(self, key):
        return self[key]


class HarmonicCalc:
    """E = 1/2 x.K.x; records where each SCF started; can fail at one point."""

    def __init__(self, K, fail_at=None):
        self.K = K
        self.x = None
        self.fail_at = fail_at
        self.starts = []
        self.settings = {}

    def set(self, name, value):
        self.settings[name] = value

    def update(self, positions=None, lattice=None):
        self.x = np.asarray(positions, dtype=float).ravel()

    def singlepoint(self, res=None, copy=False):
        self.starts.append((None if res is None else res["tag"], copy))
        if self.fail_at is not None and np.allclose(self.x, self.fail_at):
            raise RuntimeError("SCF not converged")
        return HarmonicResult(
            energy=0.5 * self.x @ self.K @ self.x,
            gradient=self.K @ self.x,
            tag="point",
        )


def _k(n):
    rng = np.random.default_rng(7)
    a = rng.normal(size=(n, n))
    return a @ a.T + n * np.eye(n)


def test_fd_hessian_is_the_hessian(engine):
    K = _k(6)
    calc = HarmonicCalc(K)
    x0 = np.linspace(-0.3, 0.4, 6)
    reference = HarmonicResult(energy=0.0, gradient=K @ x0, tag="reference")
    H, energies = engine.fd_hessian(calc, x0, reference, delta=0.01)
    assert np.allclose(H, K)
    assert np.allclose(H, H.T)
    # the energies in the order (j, +), (j, -)
    for j in range(6):
        for k, sign in enumerate((1, -1)):
            x = x0.copy()
            x[j] += sign * 0.01
            assert energies[2 * j + k] == pytest.approx(0.5 * x @ K @ x)
    # every point started from the reference, which is left as it was
    assert calc.starts == [("reference", True)] * 12
    assert reference["tag"] == "reference"
    # and the calculator is back at the reference structure
    assert np.allclose(calc.x, x0)


def test_fd_hessian_point_not_converged_gives_nan(engine):
    K = _k(3)
    x0 = np.zeros(3)
    bad = x0.copy()
    bad[1] -= 0.01
    calc = HarmonicCalc(K, fail_at=bad)
    reference = HarmonicResult(energy=0.0, gradient=K @ x0, tag="reference")
    H, energies = engine.fd_hessian(calc, x0, reference, delta=0.01)
    assert np.isnan(energies[3]) and not np.isnan(energies[2])
    assert np.isnan(H[:, 1]).all() and np.isnan(H[1, :]).all()
    assert np.isfinite(H[0, 0]) and np.isfinite(H[2, 2])
    assert np.allclose(calc.x, x0)


def test_thread_settings_before_tblite_loads(engine):
    """OpenBLAS on one thread and a 1 GB OpenMP stack, unless already set."""
    import os

    assert os.environ.get("OPENBLAS_NUM_THREADS") is not None
    assert os.environ.get("OMP_STACKSIZE") is not None
