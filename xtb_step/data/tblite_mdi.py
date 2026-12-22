#!/usr/bin/env python3
"""
tblite_mdi.py -- MDI engine wrapping the tblite tight-binding library.

Supports GFN1-xTB, GFN2-xTB, and IPEA1-xTB via the tblite Python API, for use
with LAMMPS fix mdi/qm as the MD driver.

Like mopac_mdi.py, this needs **no input file**: the atom count, atomic
numbers, coordinates, and (for periodic systems) the cell all arrive over the
MDI handshake from the driver -- LAMMPS sends >NATOMS, >ELEMENTS (the
``elements`` keyword on the fix mdi/qm line makes it send atomic numbers),
>COORDS and >CELL. The tblite Calculator is built lazily on the first
energy/force request, once those have been received; on later steps the
geometry (and cell, for NPT) is pushed in with calc.update().

Usage -- TCP mode (two terminals, simplest for testing):
    Terminal 1:
        python tblite_mdi.py \\
            -mdi "-role ENGINE -name TBLITE -method TCP -port 8021" \\
            --method GFN2-xTB
    Terminal 2:
        mpirun -np 1 lmp -in in.tblite_nvt \\
            -mdi "-role DRIVER -name LAMMPS -method TCP -port 8021"

Units: MDI and tblite.interface both use Bohr / Hartree, so coordinates,
lattice, energy, gradient and virial pass through without conversion.

Threads: honors OMP_NUM_THREADS / MKL_NUM_THREADS from the environment (the
LAMMPS step sets these from the [xtb-step] seamm.ini config). OpenBLAS is kept to
one thread (OPENBLAS_NUM_THREADS=1, unless set): tblite's own OpenMP threads are the
parallelism, and an OpenBLAS built with pthreads otherwise starts as many threads
again inside them, which fight for the cores. On a 4-core Slurm allocation that
made 3-thread GFN2 gradients 20x slower than 1 thread (63 atoms, 0.58 vs 0.03 s;
SEAMM Design 2026-12-21). And each OpenMP thread gets a 1 GB stack (OMP_STACKSIZE,
unless set): with the default, 4 threads crashed (SIGSEGV) at 648 atoms.

Finite-difference Hessian: the custom <FD_HESSIAN command computes the central-
difference Hessian of the gradient here, in the engine, each displaced point's SCF
started from the reference structure's, so the driver needs one command instead of
two or three per point (>FD_DELTA sets the displacement, <FD_ENERGIES gives the
points' energies, for the driver's checks).

Logging: --log-level INFO (default) is terse -- lifecycle plus one energy line
per step; DEBUG adds every MDI command. tblite's own output is controlled
separately by --verbosity (default silent).
"""

import argparse
import json
import logging
import os
from pathlib import Path
import sys
import numpy as np

# Before tblite (and so OpenBLAS and OpenMP) is loaded; see "Threads" above
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("OMP_STACKSIZE", "1G")

# The settings record (data/tblite_settings.py, beside this script)
sys.path.insert(0, str(Path(__file__).resolve().parent))
from tblite_settings import settings_record  # noqa: E402

# mpi4py must be imported before mdi in MPI mode so that MPI_Init has
# already been called when MDI_Init splits the communicator.
try:
    from mpi4py import MPI  # noqa: F401  (imported for its MPI_Init side effect)

    _mpi_available = True
except ImportError:
    _mpi_available = False

logger = logging.getLogger("tblite-mdi")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def parse_args():
    p = argparse.ArgumentParser(description="tblite MDI engine for LAMMPS fix mdi/qm")
    p.add_argument(
        "-mdi",
        required=True,
        help="MDI initialization string passed directly to MDI_Init",
    )
    p.add_argument(
        "--method",
        default="GFN2-xTB",
        choices=["GFN1-xTB", "GFN2-xTB", "IPEA1-xTB"],
        help="xTB Hamiltonian (default: GFN2-xTB)",
    )
    p.add_argument(
        "--charge",
        type=float,
        default=0.0,
        help="Total charge of the system (default: 0)",
    )
    p.add_argument(
        "--uhf",
        type=int,
        default=0,
        help="Number of unpaired electrons (default: 0)",
    )
    p.add_argument(
        "--accuracy",
        type=float,
        default=1.0,
        help="tblite's numerical accuracy: the SCF and integral thresholds scale "
        "with it (default 1.0; smaller is tighter, e.g. 1e-4 for finite "
        "differences of gradients).",
    )
    p.add_argument(
        "--verbosity",
        type=int,
        default=0,
        help="tblite's own internal output verbosity: 0=silent, 1=minimal, "
        "2=full (default: 0). Separate from --log-level below.",
    )
    p.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Engine logging. INFO (default): lifecycle + one energy line per "
        "step (terse). DEBUG: every MDI command. WARNING: quietest.",
    )
    return p.parse_args()


#: Further attempts when the SCF does not converge, each from the superposition of
#: atomic densities rather than the previous geometry's: (max-iter, mixer-damping,
#: guess). None of them changes the converged energy, unlike a higher electronic
#: temperature would. The defaults are 250, 0.4 and 0 (SAD); 1 is the EEQ guess.
RETRIES = (
    (250, 0.4, 0),
    (1000, 0.1, 0),
    (1000, 0.1, 1),
)
DEFAULTS = (250, 0.4, 0)


def singlepoint(calc, previous, copy=False):
    """Run the SCF, retrying one that does not converge.

    Parameters
    ----------
    calc : tblite.interface.Calculator
        The calculator, at the geometry to compute.
    previous : tblite.interface.Result or None
        The previous geometry's result, to start from.
    copy : bool
        Leave ``previous`` as it is and return a new result (for starting several
        SCFs from the same one); otherwise ``previous`` is updated in place.

    Returns
    -------
    tblite.interface.Result or None
        The result, or None if no attempt converged.
    """
    try:
        return calc.singlepoint(res=previous, copy=copy)
    except RuntimeError as e:  # TBLiteRuntimeError, e.g. "SCF not converged"
        logger.warning("SCF failed (%s); retrying from a fresh start.", e)
    result = None
    try:
        for max_iter, damping, guess in RETRIES:
            calc.set("max-iter", max_iter)
            calc.set("mixer-damping", damping)
            calc.set("guess", guess)
            try:
                result = calc.singlepoint()
                logger.info(
                    "SCF converged on retry (max-iter %d, damping %g, guess %d).",
                    max_iter,
                    damping,
                    guess,
                )
                break
            except RuntimeError as e:
                logger.warning(
                    "SCF retry failed (max-iter %d, damping %g, guess %d): %s",
                    max_iter,
                    damping,
                    guess,
                    e,
                )
    finally:
        max_iter, damping, guess = DEFAULTS
        calc.set("max-iter", max_iter)
        calc.set("mixer-damping", damping)
        calc.set("guess", guess)
    return result


#: The default displacement for <FD_HESSIAN, bohr (as seamm_exec's)
FD_DELTA = 0.01


def fd_hessian(calc, x0, reference, delta=FD_DELTA, lattice=None):
    """The central-difference Hessian of the gradient, in the engine.

    Each displaced point's SCF starts from the reference structure's result, so
    the Hessian does not depend on the order of the points (as the driver's
    finite differences over MDI start each from the reference orbitals, SEAMM job
    6074). The calculator is left at the reference structure.

    Parameters
    ----------
    calc : tblite.interface.Calculator
    x0 : numpy.ndarray (3N,)
        The reference coordinates, bohr.
    reference : tblite.interface.Result
        The converged result at ``x0``; not changed.
    delta : float
        The displacement, bohr.
    lattice : numpy.ndarray (3, 3) or None

    Returns
    -------
    (numpy.ndarray (3N, 3N), numpy.ndarray (6N,))
        The symmetrized Hessian (hartree/bohr^2), NaN in the columns of a point
        whose SCF did not converge; and the points' energies (hartree, NaN if not
        converged), in the order (atom-coordinate j, +), (j, -).
    """
    x0 = np.asarray(x0, dtype=float).ravel()
    n = x0.size
    hessian = np.zeros((n, n))
    energies = np.full(2 * n, np.nan)
    try:
        for j in range(n):
            gradients = []
            for k, sign in enumerate((1.0, -1.0)):
                x = x0.copy()
                x[j] += sign * delta
                calc.update(positions=x.reshape(-1, 3), lattice=lattice)
                result = singlepoint(calc, reference, copy=True)
                if result is None:
                    gradients.append(np.full(n, np.nan))
                    continue
                energies[2 * j + k] = result.get("energy")
                gradients.append(np.asarray(result.get("gradient")).ravel())
            hessian[:, j] = (gradients[0] - gradients[1]) / (2.0 * delta)
    finally:
        calc.update(positions=x0.reshape(-1, 3), lattice=lattice)
    return 0.5 * (hessian + hessian.T), energies


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def tcp_nodelay():
    """Set TCP_NODELAY on this process's connected TCP sockets: the engine's
    connection to the SEAMM driver.

    MDI writes each message as a header and then a body, and sets no TCP_NODELAY,
    so the body waits until the header is acknowledged, which the driver delays by
    up to ~40 ms (Nagle's algorithm and delayed ACKs): on Linux a command and its
    reply cost ~82 ms (ARC Owl, 2026-12-21). The driver (seamm_mdi) sets it on its
    end; this sets it on the engine's. Kept self-contained, since engines may run in
    environments without seamm_mdi. Off if SEAMM_MDI_NODELAY is 0, no, false or
    off. Returns the number of sockets set.
    """
    import socket
    import stat

    value = os.environ.get("SEAMM_MDI_NODELAY", "1").strip().lower()
    if value in ("0", "no", "false", "off"):
        return 0
    fd_dir = "/proc/self/fd" if os.path.isdir("/proc/self/fd") else "/dev/fd"
    try:
        fds = [int(name) for name in os.listdir(fd_dir) if name.isdigit()]
    except OSError:
        return 0
    n = 0
    for fd in fds:
        try:
            if not stat.S_ISSOCK(os.fstat(fd).st_mode):
                continue
            s = socket.socket(fileno=fd)
        except OSError:
            continue
        try:
            if (
                s.family in (socket.AF_INET, socket.AF_INET6)
                and s.type == socket.SOCK_STREAM
            ):
                s.getpeername()  # connected sockets only
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                n += 1
        except OSError:
            pass
        finally:
            s.detach()  # leave the descriptor open
    return n


def main():
    args = parse_args()

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(levelname)s: %(message)s",
        stream=sys.stdout,
    )

    try:
        import mdi
    except ImportError:
        sys.exit("ERROR: mdi not found. conda install -c conda-forge pymdi")
    try:
        from tblite.interface import Calculator
    except ImportError:
        sys.exit("ERROR: tblite not found. conda install -c conda-forge tblite-python")

    mdi.MDI_Init(args.mdi)
    comm = mdi.MDI_Accept_Communicator()
    n = tcp_nodelay()
    logger.debug(f"TCP_NODELAY on {n} socket(s)")
    # The settings of the last energy/gradient run (no analytic Hessian here)
    records = {"energy": None, "hessian": None}

    mdi.MDI_Register_node("@DEFAULT")
    for _cmd in [
        "<NATOMS",  # engine sends natoms (fix mdi/qm normally sends >NATOMS)
        ">NATOMS",  # driver sends natoms to engine
        "<NAME",  # engine sends its name
        ">ELEMENTS",  # driver sends atomic numbers
        ">COORDS",  # driver sends coordinates (Bohr)
        ">CELL",  # driver sends cell matrix (Bohr)
        "SCF",  # driver triggers the calculation
        "<ENERGY",  # driver requests energy (Hartree)
        "<FORCES",  # driver requests forces (Hartree/Bohr)
        "<STRESS",  # driver requests stress (Hartree/Bohr^3)
        "<FINGERPRINT_LENGTH",  # the settings record's length (seamm_mdi)
        "<FINGERPRINT",  # the settings record, JSON
        ">FD_DELTA",  # the displacement for <FD_HESSIAN, bohr (seamm_mdi)
        "<FD_HESSIAN",  # finite-difference Hessian of the gradient (seamm_mdi)
        "<FD_ENERGIES",  # the energies of its displaced points (seamm_mdi)
        "EXIT",  # driver signals end of simulation
    ]:
        mdi.MDI_Register_command("@DEFAULT", _cmd)

    logger.info("MDI connection established. method=%s", args.method)

    # ----------------------------------------------------------------
    # State accumulated from the MDI handshake -- no input file.
    # ----------------------------------------------------------------
    natoms = None
    atomic_numbers = None
    coords_bohr = None  # (3*natoms,) Bohr
    cell_flat = None  # (9,) Bohr
    is_periodic = False
    have_elements = False
    have_coords = False

    calc = None
    result = None
    recompute = True
    n_failed = 0
    fd_delta = FD_DELTA
    fd_energies = None

    def build_calculator():
        """Construct the tblite Calculator from the handshake data (once)."""
        nonlocal calc
        lattice = cell_flat.reshape(3, 3) if is_periodic else None
        periodic = np.array([True, True, True]) if is_periodic else None
        calc = Calculator(
            method=args.method,
            numbers=atomic_numbers,
            positions=coords_bohr.reshape(-1, 3),
            lattice=lattice,
            periodic=periodic,
            charge=float(args.charge),
            uhf=args.uhf,
        )
        calc.set("verbosity", args.verbosity)
        calc.set("accuracy", args.accuracy)
        logger.info(
            "tblite Calculator built: natoms=%d, periodic=%s, accuracy=%g",
            natoms,
            is_periodic,
            args.accuracy,
        )

    def compute():
        """Build the calculator if needed, push the current geometry, run SCF."""
        nonlocal result, n_failed
        if not (have_elements and have_coords):
            raise RuntimeError(
                "energy/forces requested before >ELEMENTS and >COORDS were "
                "received over MDI -- check the LAMMPS fix mdi/qm line includes "
                "the 'elements' keyword so the driver sends atomic numbers."
            )
        if calc is None:
            build_calculator()
        else:
            lattice = cell_flat.reshape(3, 3) if is_periodic else None
            calc.update(positions=coords_bohr.reshape(-1, 3), lattice=lattice)
        # res=result warm-starts the SCF from the previous step's density;
        # copy=False updates the result in place. A failed SCF is retried in ways
        # that do not change the converged energy; if none converges, the result
        # is None and the driver gets NaN, so one point cannot end the engine.
        result = singlepoint(calc, result)
        if result is None:
            n_failed += 1
            logger.warning(
                "SCF did not converge for this geometry after %d attempts; "
                "sending NaN (%d failed so far).",
                len(RETRIES) + 1,
                n_failed,
            )
        else:
            logger.debug("energy = %.10f Ha", result.get("energy"))
            records["energy"] = settings_record(args.method, args.accuracy)

    # ----------------------------------------------------------------
    # MDI event loop
    # ----------------------------------------------------------------
    logger.info("Entering MDI event loop ...")

    while True:
        command = mdi.MDI_Recv_Command(comm)
        logger.debug("command: %r", command)

        if command == "<NATOMS":
            mdi.MDI_Send(natoms, 1, mdi.MDI_INT, comm)

        elif command == ">NATOMS":
            raw = mdi.MDI_Recv(1, mdi.MDI_INT, comm)
            natoms = int(np.asarray(raw).flat[0])
            atomic_numbers = np.zeros(natoms, dtype=int)
            coords_bohr = np.zeros(3 * natoms)
            logger.debug(">NATOMS: %d", natoms)

        elif command == "<NAME":
            mdi.MDI_Send("TBLITE", mdi.MDI_NAME_LENGTH, mdi.MDI_CHAR, comm)

        elif command == ">ELEMENTS":
            # Driver sends one atomic number per atom -- this is our element map.
            raw = mdi.MDI_Recv(natoms, mdi.MDI_INT, comm)
            atomic_numbers[:] = np.asarray(raw)
            have_elements = True
            calc = None  # element set fixed at construction; (re)build with it
            recompute = True

        elif command == ">COORDS":
            raw = mdi.MDI_Recv(3 * natoms, mdi.MDI_DOUBLE, comm)
            coords_bohr[:] = np.asarray(raw)
            have_coords = True
            recompute = True

        elif command == ">CELL":
            raw = mdi.MDI_Recv(9, mdi.MDI_DOUBLE, comm)
            cell_flat = np.asarray(raw, dtype=float)
            is_periodic = True
            recompute = True

        elif command in ("SCF", "<ENERGY", "<FORCES", "<STRESS"):
            if recompute or calc is None:
                compute()
                recompute = False

            if command == "<ENERGY":
                # tblite Hartree -> MDI Hartree: no conversion
                energy = np.nan if result is None else result.get("energy")
                mdi.MDI_Send(energy, 1, mdi.MDI_DOUBLE, comm)
            elif command == "<FORCES":
                # gradient (dE/dx, Hartree/Bohr); MDI force = -dE/dx -> negate
                if result is None:
                    forces = np.full(3 * natoms, np.nan)
                else:
                    forces = -result.get("gradient").ravel()
                mdi.MDI_Send(forces, 3 * natoms, mdi.MDI_DOUBLE, comm)
            elif command == "<STRESS":
                if not is_periodic:
                    raise RuntimeError("<STRESS requested for a non-periodic system")
                if result is None:
                    stress = np.full(9, np.nan)
                else:
                    # virial W (Hartree, 3x3); intensive Cauchy stress sigma =
                    # -W/V (tensile positive, Ha/Bohr^3). Sign verified
                    # empirically via the compress/expand test.
                    virial = result.get("virial")
                    volume = abs(np.linalg.det(cell_flat.reshape(3, 3)))  # Bohr^3
                    stress = -virial / volume
                mdi.MDI_Send(np.ravel(stress), 9, mdi.MDI_DOUBLE, comm)

        elif command == ">FD_DELTA":
            raw = mdi.MDI_Recv(1, mdi.MDI_DOUBLE, comm)
            fd_delta = float(np.asarray(raw).flat[0])

        elif command == "<FD_HESSIAN":
            if recompute or calc is None:
                compute()
                recompute = False
            n3 = 3 * natoms
            if result is None:
                hessian = np.full((n3, n3), np.nan)
                fd_energies = np.full(2 * n3, np.nan)
            else:
                lattice = cell_flat.reshape(3, 3) if is_periodic else None
                hessian, fd_energies = fd_hessian(
                    calc, coords_bohr, result, fd_delta, lattice=lattice
                )
                logger.info(
                    "Finite-difference Hessian: %d points, delta %g bohr%s.",
                    2 * n3,
                    fd_delta,
                    (
                        f", {int(np.isnan(fd_energies).sum())} not converged"
                        if np.isnan(fd_energies).any()
                        else ""
                    ),
                )
            mdi.MDI_Send(hessian.ravel(), n3 * n3, mdi.MDI_DOUBLE, comm)

        elif command == "<FD_ENERGIES":
            n6 = 6 * natoms
            values = np.full(n6, np.nan) if fd_energies is None else fd_energies
            mdi.MDI_Send(values, n6, mdi.MDI_DOUBLE, comm)

        elif command in ("<FINGERPRINT_LENGTH", "<FINGERPRINT"):
            # The settings of the last calculation, as JSON {"energy": record,
            # "hessian": None}: the length first, then that many characters.
            text = json.dumps(records, sort_keys=True)
            if command == "<FINGERPRINT_LENGTH":
                mdi.MDI_Send(len(text), 1, mdi.MDI_INT, comm)
            else:
                mdi.MDI_Send(text, len(text), mdi.MDI_CHAR, comm)

        elif command == "EXIT":
            logger.info("EXIT -- shutting down.")
            break

        else:
            logger.warning("unrecognised command %r", command)

    logger.info("Done.")


if __name__ == "__main__":
    main()
