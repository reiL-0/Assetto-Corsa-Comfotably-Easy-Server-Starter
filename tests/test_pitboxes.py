from app import pitboxes


def test_the_box_nearest_the_exit_is_first_whatever_its_slot_number():
    lane = [(float(x), 0.0) for x in range(0, 100, 5)]   # the lane runs along +x: the exit is at x = 95
    boxes = {"0": [10.0, 0.0, 6.0], "1": [90.0, 0.0, -6.0], "2": [50.0, 0.0, 6.0]}
    ranked = pitboxes.exit_order(boxes, lane)
    assert ranked == ["1", "2", "0"]
    assert pitboxes.assign(["pole", "second", "third"], ranked) == {"pole": "1", "second": "2", "third": "0"}


def test_two_boxes_side_by_side_tie_on_the_lower_slot_and_no_lane_falls_back_to_slot_order():
    lane = [(float(x), 0.0) for x in range(0, 50, 5)]
    assert pitboxes.exit_order({"5": [20.0, 0.0, 6.0], "3": [20.0, 0.0, -6.0]}, lane) == ["3", "5"]
    assert pitboxes.exit_order({"2": [1.0, 0.0, 1.0], "10": [1.0, 0.0, 1.0]}, []) == ["2", "10"]


def test_a_grid_longer_than_the_boxes_leaves_the_last_ones_out():
    assert pitboxes.assign(["a", "b", "c"], ["7"]) == {"a": "7"}
