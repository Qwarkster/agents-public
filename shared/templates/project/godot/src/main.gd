extends Node2D

## Starter scene. Keep this the only node in main.tscn: the rest of the tree
## (playfield, HUD, overlays) is built in code so the .tscn never needs hand
## editing and cannot break on node renames or uid churn.

const TITLE := "{{slug}}"

var _label: Label


func _ready() -> void:
	_label = Label.new()
	_label.name = "Title"
	_label.text = TITLE
	_label.position = Vector2(24, 24)
	add_child(_label)
	print("%s ready: viewport %s" % [TITLE, get_viewport_rect().size])
