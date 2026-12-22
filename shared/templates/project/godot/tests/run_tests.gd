extends SceneTree

## Minimal deterministic test runner: no plugin, no network, no display.
##
##   bash tools/verify.sh
##   godot --headless --script res://tests/run_tests.gd --seed=1234 [--filter=smoke]
##
## Every `res://tests/test_*.gd` extends RefCounted. The runner gives each file a
## suite object through `setup(suite)` and then calls every `test_*` method.
## Assert with `suite.check(condition, message)` and
## `suite.eq(actual, expected, message)`. Exit code is 1 when anything fails, so
## this is the local gate. A runtime error in a test is a SCRIPT ERROR in the log
## and tools/verify.sh treats it as a failure too.

const DEFAULT_SEED := 1234

var _seed: int = DEFAULT_SEED
var _filter: String = ""
var _passed: int = 0
var _failed: int = 0
var _failures: PackedStringArray = PackedStringArray()


var _started := false


func _init() -> void:
	_parse_args()


func _initialize() -> void:
	print("run_tests: seed=%d filter=%s" % [_seed, _filter if _filter else "*"])


## Run on the first frame, not in `_init`/`_initialize`: only then is `root`
## fully in the tree, so `add_child` fires `_ready` on the node under test.
func _process(_delta: float) -> bool:
	if _started:
		return true
	_started = true
	seed(_seed)
	for script_path in _test_scripts():
		_run_script(script_path)
	for failure in _failures:
		printerr("FAIL: %s" % failure)
	print("%d passed, %d failed" % [_passed, _failed])
	quit(1 if _failed > 0 else 0)
	return true


func test_seed() -> int:
	return _seed


func check(condition: bool, message: String) -> void:
	if not condition:
		_fail(message)


func eq(actual: Variant, expected: Variant, message: String) -> void:
	if actual != expected:
		_fail("%s (expected %s, got %s)" % [message, str(expected), str(actual)])


func _fail(message: String) -> void:
	_failed += 1
	_failures.append(message)


func _parse_args() -> void:
	for arg in OS.get_cmdline_args() + OS.get_cmdline_user_args():
		if arg.begins_with("--seed="):
			_seed = int(arg.trim_prefix("--seed="))
		elif arg.begins_with("--filter="):
			_filter = arg.trim_prefix("--filter=")


func _test_scripts() -> PackedStringArray:
	var found := PackedStringArray()
	for file_name in DirAccess.get_files_at("res://tests"):
		if not (file_name.begins_with("test_") and file_name.ends_with(".gd")):
			continue
		if not _filter.is_empty() and not file_name.contains(_filter):
			continue
		found.append("res://tests/" + file_name)
	found.sort()
	return found


func _run_script(script_path: String) -> void:
	var script: Script = load(script_path)
	if script == null:
		_fail("%s: could not load test script" % script_path)
		return
	var suite = script.new()
	suite.setup(self)
	for method in script.get_script_method_list():
		var method_name: String = method["name"]
		if not method_name.begins_with("test_"):
			continue
		var failed_before := _failed
		suite.call(method_name)
		if _failed == failed_before:
			_passed += 1
			print("PASS %s::%s" % [script_path, method_name])
		else:
			print("FAIL %s::%s" % [script_path, method_name])
