import sys
from types import SimpleNamespace

from vast_benchmarking import benchmarks


def test_cuda_timer_bounds_pending_work(monkeypatch):
    submitted = completed = peak = 0

    class Event:
        def record(self):
            self.mark = submitted

        def synchronize(self):
            nonlocal completed
            completed = self.mark

    def synchronize():
        nonlocal completed
        completed = submitted

    def launch():
        nonlocal submitted, peak
        submitted += 1
        peak = max(peak, submitted - completed)

    cuda = SimpleNamespace(Event=Event, synchronize=synchronize)
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(cuda=cuda))
    monkeypatch.setattr(benchmarks, "time", SimpleNamespace(perf_counter=lambda: submitted / 100))
    assert benchmarks._cuda_elapsed(launch, 1) == (100, 1.0)
    assert peak <= 32
    assert completed == submitted
