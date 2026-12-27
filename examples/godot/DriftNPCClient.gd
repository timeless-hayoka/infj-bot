# DriftNPCClient.gd — Drop-in Godot 4 client for PHI // DRIFT (drift_npc_adapter.py)
#
# Quick setup:
#   1. Start the adapter locally:
#        python3 drift_npc_adapter.py serve --db-path ./slot1.db --port 8765 --no-llm
#   2. Attach this script to a Node in your scene (or register it as an Autoload).
#   3. Connect to `response_received` / `request_failed` and call `remember()`, `tick()`, `ask_npc()`.
#
# Example:
#   $DriftNPCClient.remember("merchant_mara", "bridge_promise", "Broke promise and sold the key", -0.6, 0.4)
#   $DriftNPCClient.tick("merchant_mara", 4.0)
#   $DriftNPCClient.ask_npc("merchant_mara", "Still friends?")

extends Node
class_name DriftNPCClient

@export var base_url: String = "http://127.0.0.1:8765"

signal response_received(endpoint: String, data: Dictionary)
signal request_failed(endpoint: String, status_code: int, message: String)

var _http: HTTPRequest
var _pending_endpoint: String = ""


func _ready() -> void:
	_http = HTTPRequest.new()
	add_child(_http)
	_http.request_completed.connect(_on_request_completed)


func remember(
	npc_id: String,
	fact_key: String,
	fact_value: String,
	trust_delta: float = 0.0,
	stress_delta: float = 0.0,
	fatigue_delta: float = 0.0,
	source_event: String = "godot_event"
) -> void:
	_post_json("/remember", {
		"npc_id": npc_id,
		"fact_key": fact_key,
		"fact_value": fact_value,
		"trust_delta": trust_delta,
		"stress_delta": stress_delta,
		"fatigue_delta": fatigue_delta,
		"source_event": source_event,
	})


func tick(npc_id: String, hours: float) -> void:
	_post_json("/tick", {
		"npc_id": npc_id,
		"hours": hours,
	})


func get_context(npc_id: String, player_message: String = "") -> void:
	_post_json("/context", {
		"npc_id": npc_id,
		"player_message": player_message,
	})


func ask_npc(npc_id: String, player_message: String) -> void:
	_post_json("/respond", {
		"npc_id": npc_id,
		"player_message": player_message,
	})


func get_state(npc_id: String) -> void:
	_get_json("/state/" + npc_id.uri_encode())


func _get_json(endpoint: String) -> void:
	_pending_endpoint = endpoint
	var err := _http.request(base_url + endpoint)
	if err != OK:
		request_failed.emit(endpoint, -1, "HTTPRequest failed to start (code %d)" % err)


func _post_json(endpoint: String, payload: Dictionary) -> void:
	_pending_endpoint = endpoint
	var headers := PackedStringArray(["Content-Type: application/json"])
	var body := JSON.stringify(payload)
	var err := _http.request(base_url + endpoint, headers, HTTPClient.METHOD_POST, body)
	if err != OK:
		request_failed.emit(endpoint, -1, "HTTPRequest failed to start (code %d)" % err)


func _on_request_completed(
	result: int,
	response_code: int,
	_headers: PackedStringArray,
	body: PackedByteArray
) -> void:
	var endpoint := _pending_endpoint
	if result != HTTPRequest.RESULT_SUCCESS:
		request_failed.emit(endpoint, response_code, "Transport error (result %d)" % result)
		return

	var text := body.get_string_from_utf8()
	var parsed = JSON.parse_string(text)
	if typeof(parsed) != TYPE_DICTIONARY:
		request_failed.emit(endpoint, response_code, "Invalid JSON response")
		return

	if response_code >= 200 and response_code < 300 and parsed.get("ok", false):
		response_received.emit(endpoint, parsed)
	else:
		request_failed.emit(endpoint, response_code, str(parsed.get("error", "Unknown error")))
