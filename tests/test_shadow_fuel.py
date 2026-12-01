from app.live.shadow import Shadow


def test_fuel_observations_are_informative():
    shadow = Shadow()
    shadow.observe_update(1, 'guid', (0, 0, 0), (10, 0, 0), 3, 3000, 0, mono=1)
    shadow.observe_lap(1, 'guid', 60000, 1, mono=2)
    assert shadow.observe_fuel(1, 'guid', 10, False) == []
    for lap in range(2, 5):
        shadow.observe_lap(1, 'guid', 60000, lap, mono=lap)
    assert shadow.observe_fuel(1, 'guid', 10, False) == [{'key': 'fuel_frozen', 'level': 'info'}]
    assert shadow.observe_fuel(1, 'guid', 11, False) == [{'key': 'refuel_moving', 'level': 'info'}]


def test_damage_after_server_impact():
    shadow = Shadow()
    shadow.observe_update(1, 'guid', (0, 0, 0), (20, 0, 0), 3, 3000, 0, mono=1)
    shadow.observe_fuel(1, 'guid', None, None, [0, 0])
    shadow.observe_impact(1, 'guid')
    assert shadow.observe_fuel(1, 'guid', None, None, [0, 0]) == [{'key': 'damage_frozen', 'level': 'info'}]
