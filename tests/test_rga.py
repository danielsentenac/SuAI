from suai import rga


def test_running_rules():
    avail = {"VAC_LINK_PR_RGAGe4_RUNNING", "VAC_TOWERBS_RGAGd4_Control"}
    assert rga.running_channel("VAC_LINK_PR_RGAGe4", avail) == "VAC_LINK_PR_RGAGe4_RUNNING"
    assert rga.running_channel("VAC_TOWERBS_RGAGd4", avail) == "VAC_TOWERBS_RGAGd4_Control"
    assert rga.running_channel("VAC_X_RGAGa1", avail) is None
    assert rga.is_running("A_RUNNING", 1.0) is True and rga.is_running("A_RUNNING", 0.0) is False
    assert rga.is_running("A_Control", 2.0) is True
    assert rga.is_running("A_Control", 1.0) is False and rga.is_running("A_Control", 0.0) is False
    assert rga.is_running("A_Control", float("nan")) is None
    assert rga.mass_channel("VAC_TOWERBS_RGAGd4", 28) == "VAC_TOWERBS_RGAGd4_028"
