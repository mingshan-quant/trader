"""断档期间核实划转，继续判线。持仓数量冲突时一律停发。"""
from unittest.mock import call, patch

import pytest
import test_guard_history as history

from ops.risk import halt
from ops.risk.halt import Guard

fixture, two_positions = history.fixture, history.two_positions
EXITS = [call("1", ordertype="market"), call("9", ordertype="market")]


def test_unreadable_gap_does_not_block_halt(two_positions):
    root, ex, ft, now = two_positions
    marker = root / "continuity"
    marker.write_text("{}")
    def fail(path, read=halt.Path.read_bytes):
        if path == marker: raise PermissionError
        return read(path)
    with Guard(root, ex, ft) as g, patch.object(halt.Path, "read_bytes", fail):
        saved = g.journal.read_bytes()
        assert g.step() == "hold" and not (root / ".writer").read_bytes()
        assert g.journal.read_bytes() == saved
        now[0] += 6
        ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = "80"
        assert g.step() == "halt" and ft.forceexit.call_args_list == EXITS
        assert marker.read_text() == "{}" and (root / "halt").exists()


def test_continuity_uses_latest_nav_for_withdrawal(fixture):
    # 从 1.25 到 1.10 后转出 55，剩 50 份。断档原件和指纹不变，判线附档从原账接续。
    root, ex, ft, now = fixture
    account = ex.fapiPrivateV2GetAccount.return_value
    marker = root / "continuity"
    account["totalMarginBalance"] = "125"
    with Guard(root, ex, ft) as g:
        assert g.step() == "ready"
        g.event("continuity", "净值记录无法证明连续，请明山处理")
        saved = g.journal.read_bytes(), g.tip.read_bytes(), marker.read_bytes()
    now[0] += 6
    account["totalMarginBalance"] = "110"
    with Guard(root, ex, ft) as g:
        assert g.step() == "hold" and not (root / ".writer").read_bytes()
    now[0] += 6
    account.update(totalMarginBalance="55", totalWalletBalance="45")
    ex.fapiPrivateGetIncome.return_value = [dict(incomeType="TRANSFER", asset="USDT", tranId=7, time=115000, income="-55")]
    with Guard(root, ex, ft) as g:
        assert g.step() == "hold" and not (root / ".writer").read_bytes() and marker.exists()
        assert saved == (g.journal.read_bytes(), g.tip.read_bytes(), marker.read_bytes())
        _, base, digest, _ = halt.snapshot(g.journal)
        assert g.tip.read_text() == digest
        _, state, _, parent = halt.snapshot(root / ".line")
        assert parent == digest and state["sequence"] == base["sequence"] + 1
        nav = state["nav"]
        assert not nav["locked"] and not (root / "halt").exists()
        assert (nav["shares"], nav["value"], nav["peak"]) == ("50", "11/10", "5/4")
    assert len(list((root / "events").iterdir())) == 1


@pytest.mark.parametrize("first", [True, False])
@pytest.mark.parametrize("amount", ["0.332", "0"])
def test_conflicting_position_stops_permit_in_either_order(two_positions, first, amount):
    root, ex, ft, now = two_positions
    positions = ex.fapiPrivateV3GetPositionRisk.return_value
    extra = [dict(positions[0], positionAmt=amount)]
    with Guard(root, ex, ft) as g:
        assert g.step() == "ready"
    with Guard(root, ex, ft) as g:
        # 数量或止损也对不上时是 hold，只有逐仓未核平时是 margin。两者都不得发许可。
        blocked = "hold" if not first and amount != "0" else "margin"
        for rows, want in [(extra + positions if first else positions + extra, blocked), (positions, "ready"),
                           (positions + [dict(positions[0], positionAmt="0.0890")], "ready")]:
            now[0] += 6
            ex.fapiPrivateV3GetPositionRisk.return_value = rows
            assert g.step() == want and bool((root / ".writer").read_bytes()) == (want == "ready")
    ft.forceexit.assert_not_called()
