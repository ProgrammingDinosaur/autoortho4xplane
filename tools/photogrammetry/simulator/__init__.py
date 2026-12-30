"""Photo Lab. Windows developer host for the checkout's plugin and mesh worker."""
import os

# As in the real worker. The ground fit solves small systems, and on a busy PC
# a thread per core makes each of them take seconds. Set before numpy loads.
for _name in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_name, "1")
