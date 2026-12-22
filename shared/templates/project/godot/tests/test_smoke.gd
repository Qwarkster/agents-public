extends RefCounted

## Smoke tests for a freshly seeded project. Keep them green; replace with real
## tests as `src/core/` grows.

const ACTION_NAMES := [
	"move_left",
	"move_right",
	"soft_drop",
	"hard_drop",
	"rotate_cw",
	"rotate_ccw",
	"hold",
	"pause",
	"restart",
]

var _t


func setup(suite) -> void:
	_t = suite


func test_main_scene_instantiates() -> void:
	var packed: PackedScene = load("res://main.tscn")
	_t.check(packed != null, "main.tscn loads")
	if packed == null:
		return
	var main: Node = packed.instantiate()
	_t.check(main != null, "main.tscn instantiates")
	_t.eq(main.get_script().resource_path, "res://src/main.gd", "main.tscn uses src/main.gd")
	_t.eq(main.get_child_count(), 0, "main.tscn stays a single root node")
	main.free()


func test_main_builds_its_label_in_code() -> void:
	var main: Node = (load("res://main.tscn") as PackedScene).instantiate()
	_t.root.add_child(main)
	_t.check(main.has_node("Title"), "main.gd adds the Title label in _ready")
	_t.eq(main.get_node("Title").text, "{{slug}}", "Title label shows the project slug")
	main.free()


func test_input_actions_exist() -> void:
	for action in ACTION_NAMES:
		_t.check(InputMap.has_action(action), "input action %s is declared in project.godot" % action)
		if InputMap.has_action(action):
			_t.check(not InputMap.action_get_events(action).is_empty(), "input action %s has events" % action)


func test_seeded_sequences_are_deterministic() -> void:
	_t.eq(_sequence(1234), _sequence(1234), "same seed gives the same sequence")
	_t.check(_sequence(1234) != _sequence(4321), "different seeds give different sequences")


func _sequence(seed_value: int) -> Array[int]:
	var rng := XorShift32.new(seed_value)
	var values: Array[int] = []
	for index in 5:
		values.append(rng.next())
	return values


## Small integer generator so tests never depend on the engine RNG or the clock.
class XorShift32:
	var _state: int

	func _init(seed_value: int) -> void:
		_state = seed_value & 0xFFFFFFFF
		if _state == 0:
			_state = 0x1F123BB5

	func next() -> int:
		var x := _state
		x = (x ^ (x << 13)) & 0xFFFFFFFF
		x = (x ^ (x >> 17)) & 0xFFFFFFFF
		x = (x ^ (x << 5)) & 0xFFFFFFFF
		_state = x
		return x
