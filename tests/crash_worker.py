"""Run one application through the graph and kill the process at a fault point.

Usage: python tests/crash_worker.py DB CHECKPOINTS DATASET_DIR CASE_ID APPLICATION_ID FAULT_POINT
"""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from loan_agent import db, graph, synth  # noqa: E402
from loan_agent.documents import read_pdf  # noqa: E402
from tests.conftest import NOW  # noqa: E402
from tests.fakes import FakeModel  # noqa: E402


def main(db_path: str, ckpt_path: str, dataset: str, case_id: str, application_id: str, point: str) -> None:
    truth = next(t for t in synth.make_cases() if t.case_id == case_id)
    folder = Path(dataset)
    docs = {f"payslip:{i}": read_pdf(folder / f"{case_id}-payslip-{i}.pdf").text for i in range(1, len(truth.months) + 1)}
    docs["statement:1"] = read_pdf(folder / f"{case_id}-statement.pdf").text

    def fault(at: str) -> None:
        if at == point:
            os._exit(1)

    deps = graph.Deps(db.connect(db_path), FakeModel.from_truth(truth, docs), lambda: NOW, fault)
    graph.start(graph.build_graph(deps, graph.open_checkpointer(Path(ckpt_path))), application_id)


if __name__ == "__main__":
    main(*sys.argv[1:])
    sys.exit(0)  # the fault point was never reached
