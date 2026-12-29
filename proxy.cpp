#include <vector>
#include <algorithm>
#include <map>

#include "host-raw-gadget.h"
#include "device-libusb.h"
#include "misc.h"

#ifdef HAVE_LUA
extern "C" {
#include <lua.h>
#include <lauxlib.h>
#include <lualib.h>
}
#endif

// UVC Video Streaming interface selectors (USB Video Class spec)
#define UVC_VS_PROBE_CONTROL		0x01
#define UVC_VS_COMMIT_CONTROL		0x02
#define UVC_VS_INPUT_HEADER		0x01
#define UVC_SC_VIDEOSTREAMING		0x02

// Offset of dwMaxPayloadTransferSize in UVC probe/commit response
#define UVC_PROBE_MAX_PAYLOAD_OFFSET	22

extern bool auto_remap_endpoints;
extern enum usb_device_speed device_speed;
extern std::string udc_name;

// A host polls an interrupt endpoint of a full-speed or low-speed device every
// bInterval ms, and one of the high-speed gadget every 2^(bInterval-1) * 125 us.
// Below 7, the same number means a shorter period there, so that the host takes
// the reports sooner, and it stays. From 7 on, returns the bInterval of the
// longest period that is not longer than ms, which is what a host makes of it
// for a full-speed device.
static uint8_t high_speed_interval(uint8_t ms)
{
	return ms < 7 ? ms : 32 - __builtin_clz(ms * 8);
}

// The copy of a low-speed or full-speed device runs at full speed, unless the
// UDC can only do high speed. Its driver may refuse the lower speed, or just
// not use it, and Raw Gadget does not tell, so ask the UDC.
static bool copy_below_high_speed()
{
	std::string speed;
	std::ifstream("/sys/class/udc/" + udc_name + "/current_speed") >> speed;
	return speed == "full-speed" || speed == "low-speed";
}

// The bInterval of an endpoint of the copy.
static uint8_t copy_interval(const struct usb_endpoint_descriptor *ep)
{
	bool slow_device = device_speed < USB_SPEED_HIGH;
	bool slow_copy = copy_below_high_speed();
	int interval = ep->bInterval;

	if (slow_device && !slow_copy) {
		if (usb_endpoint_xfer_int(ep))
			interval = high_speed_interval(interval);
		// 2^(bInterval-1) frames of 1 ms are 2^(bInterval+2) microframes.
		if (usb_endpoint_xfer_isoc(ep))
			interval = std::min(std::max(interval, 1) + 3, 16);
	}
	if (!usb_endpoint_xfer_int(ep) || !usb_endpoint_dir_in(ep) || !ep->bInterval)
		return interval;

	// A report that the proxy has read waits for the next poll of the host.
	// If the host polled only as often as the device has reports, each report
	// that had to wait would make all later ones late. So the host polls the
	// copy at least twice as often as this machine polls the device, which is
	// every 2^period microframes: Linux rounds ms down to a power of two, and
	// it reads a bInterval above 16, which is not valid at high speed, as ms.
	// 128 ms is the most that a copy below high speed can say in a byte, for
	// a high-speed device with a long period behind a full-speed link.
	bool ms = slow_device || ep->bInterval > 16;
	int period = ms ? 34 - __builtin_clz(ep->bInterval) : ep->bInterval - 1;
	if (slow_copy)
		return 1 << std::min(std::max(period - 4, 0), 7);
	return std::max(std::min(interval, period), 1);
}

static uint16_t find_udc_maxpacket_for_interface(uint8_t interface_number)
{
	struct raw_gadget_config *config =
		&host_device_desc.configs[host_device_desc.current_config];
	uint16_t max_limit = 0;

	for (int i = 0; i < config->config.bNumInterfaces; i++) {
		struct raw_gadget_interface *iface = &config->interfaces[i];
		for (int j = 0; j < iface->num_altsettings; j++) {
			struct raw_gadget_altsetting *alt = &iface->altsettings[j];
			if (alt->interface.bInterfaceNumber != interface_number)
				continue;
			for (int k = 0; k < alt->interface.bNumEndpoints; k++) {
				struct raw_gadget_endpoint *ep = &alt->endpoints[k];
				if (usb_endpoint_type(&ep->endpoint) != USB_ENDPOINT_XFER_ISOC)
					continue;
				if (ep->udc_maxpacket_limit &&
				    ep->udc_maxpacket_limit > max_limit)
					max_limit = ep->udc_maxpacket_limit;
			}
		}
	}

	return max_limit;
}

// Translate a gadget-side endpoint address back to the physical device's
// endpoint address. Needed for endpoint-directed class requests (e.g.,
// USB Audio SET_CUR for sampling frequency) when endpoint remapping is active.
static uint16_t remap_endpoint_for_device(uint16_t gadget_ep_addr)
{
	if (!auto_remap_endpoints)
		return gadget_ep_addr;

	struct raw_gadget_config *config =
		&host_device_desc.configs[host_device_desc.current_config];

	for (int i = 0; i < config->config.bNumInterfaces; i++) {
		struct raw_gadget_interface *iface = &config->interfaces[i];
		for (int j = 0; j < iface->num_altsettings; j++) {
			struct raw_gadget_altsetting *alt = &iface->altsettings[j];
			for (int k = 0; k < alt->interface.bNumEndpoints; k++) {
				struct raw_gadget_endpoint *ep = &alt->endpoints[k];
				if (ep->endpoint.bEndpointAddress == (uint8_t)gadget_ep_addr)
					return ep->device_bEndpointAddress;
			}
		}
	}

	return gadget_ep_addr;
}

static void clamp_uvc_probe_commit(const usb_ctrlrequest *ctrl,
				   struct usb_raw_transfer_io &io)
{
	if (!auto_remap_endpoints)
		return;
	if ((ctrl->bRequestType & USB_TYPE_MASK) != USB_TYPE_CLASS)
		return;

	uint8_t interface_number = ctrl->wIndex & 0xff;
	uint8_t selector = ctrl->wValue >> 8;
	if (selector != UVC_VS_PROBE_CONTROL && selector != UVC_VS_COMMIT_CONTROL)
		return;

	uint16_t maxp = find_udc_maxpacket_for_interface(interface_number);
	if (!maxp)
		return;

	if (io.inner.length < UVC_PROBE_MAX_PAYLOAD_OFFSET + 4)
		return;

	uint8_t *payload = (uint8_t *)io.data;
	uint8_t *p = payload + UVC_PROBE_MAX_PAYLOAD_OFFSET;
	uint32_t max_payload = (uint32_t)p[0] |
		((uint32_t)p[1] << 8) |
		((uint32_t)p[2] << 16) |
		((uint32_t)p[3] << 24);
	if (max_payload > maxp) {
		p[0] = maxp & 0xff;
		p[1] = (maxp >> 8) & 0xff;
		p[2] = 0;
		p[3] = 0;
	}
}

static struct raw_gadget_altsetting *find_altsetting(struct raw_gadget_config *config,
						    uint8_t interface_number,
						    uint8_t alt_setting)
{
	for (int i = 0; i < config->config.bNumInterfaces; i++) {
		struct raw_gadget_interface *iface = &config->interfaces[i];
		for (int j = 0; j < iface->num_altsettings; j++) {
			struct raw_gadget_altsetting *alt = &iface->altsettings[j];
			if (alt->interface.bInterfaceNumber == interface_number &&
			    alt->interface.bAlternateSetting == alt_setting)
				return alt;
		}
	}
	return NULL;
}

static struct raw_gadget_endpoint *find_first_streaming_ep(struct raw_gadget_config *config,
							  uint8_t interface_number)
{
	for (int i = 0; i < config->config.bNumInterfaces; i++) {
		struct raw_gadget_interface *iface = &config->interfaces[i];
		for (int j = 0; j < iface->num_altsettings; j++) {
			struct raw_gadget_altsetting *alt = &iface->altsettings[j];
			if (alt->interface.bInterfaceNumber != interface_number)
				continue;
			if (alt->interface.bNumEndpoints > 0)
				return &alt->endpoints[0];
		}
	}
	return NULL;
}

static void rewrite_descriptor_addresses(uint8_t descriptor_type, uint8_t descriptor_index,
					 uint8_t *data, size_t length)
{
	if (!auto_remap_endpoints)
		return;

	if (descriptor_type != USB_DT_CONFIG &&
	    descriptor_type != USB_DT_OTHER_SPEED_CONFIG)
		return;

	if (descriptor_index >= host_device_desc.device.bNumConfigurations)
		return;

	struct raw_gadget_config *config = &host_device_desc.configs[descriptor_index];
	struct raw_gadget_altsetting *current_alt = NULL;
	int current_endpoint = 0;

	size_t offset = 0;
	while (offset + 2 <= length) {
		uint8_t dlen = data[offset];
		if (!dlen)
			break;
		if (offset + dlen > length)
			break;

		uint8_t dtype = data[offset + 1];
		if (dtype == USB_DT_INTERFACE && dlen >= USB_DT_INTERFACE_SIZE) {
			uint8_t interface_number = data[offset + 2];
			uint8_t alt_setting = data[offset + 3];
			current_alt = find_altsetting(config, interface_number, alt_setting);
			current_endpoint = 0;
		}
		else if (dtype == USB_DT_ENDPOINT && dlen >= USB_DT_ENDPOINT_SIZE) {
			if (current_alt && current_endpoint < current_alt->interface.bNumEndpoints) {
				struct raw_gadget_endpoint *ep = &current_alt->endpoints[current_endpoint];
				data[offset + 2] = ep->endpoint.bEndpointAddress;
				if (offset + 6 < length) {
					uint16_t maxp = ep->endpoint.wMaxPacketSize;
					data[offset + 4] = maxp & 0xff;
					data[offset + 5] = (maxp >> 8) & 0xff;
				}
				// Also rewrite bInterval (offset 6 in endpoint descriptor).
				if (offset + 7 <= length)
					data[offset + 6] = copy_interval(&ep->endpoint);
				current_endpoint++;
			}
		}
		else if (dtype == USB_DT_CS_INTERFACE && dlen > 6) {
			if (current_alt && current_alt->interface.bInterfaceClass == USB_CLASS_VIDEO) {
				uint8_t subtype = data[offset + 2];
				// VideoStreaming Input Header descriptor: bEndpointAddress at offset 6.
				if (subtype == UVC_VS_INPUT_HEADER &&
				    current_alt->interface.bInterfaceSubClass == UVC_SC_VIDEOSTREAMING) {
					if (offset + 6 < length) {
						struct raw_gadget_endpoint *ep = NULL;
						if (current_alt->interface.bNumEndpoints > 0) {
							ep = &current_alt->endpoints[0];
						}
						else {
							ep = find_first_streaming_ep(config,
								current_alt->interface.bInterfaceNumber);
						}
						if (ep)
							data[offset + 6] = ep->endpoint.bEndpointAddress;
					}
				}
			}
		}

		offset += dlen;
	}
}

// Give the host the bInterval that the gadget's endpoints get.
static void convert_descriptor_intervals(uint8_t *data, size_t length)
{
	size_t offset = 0;
	while (offset + 2 <= length) {
		uint8_t dlen = data[offset];
		if (!dlen || offset + dlen > length)
			break;

		if (data[offset + 1] == USB_DT_ENDPOINT && dlen >= USB_DT_ENDPOINT_SIZE) {
			// The struct has two more bytes, which only audio endpoints have.
			struct usb_endpoint_descriptor ep = {};
			memcpy(&ep, data + offset, USB_DT_ENDPOINT_SIZE);
			data[offset + 6] = copy_interval(&ep);
		}

		offset += dlen;
	}
}

static void maybe_override_descriptor(struct usb_ctrlrequest *ctrl,
				      struct usb_raw_transfer_io &io)
{
	if ((ctrl->bRequestType & USB_TYPE_MASK) != USB_TYPE_STANDARD)
		return;
	if (ctrl->bRequest != USB_REQ_GET_DESCRIPTOR)
		return;

	uint8_t descriptor_type = ctrl->wValue >> 8;
	uint8_t descriptor_index = ctrl->wValue & 0xff;
	// With remapping, the bInterval comes from the gadget's endpoints too.
	if (auto_remap_endpoints)
		rewrite_descriptor_addresses(descriptor_type, descriptor_index,
					     (uint8_t *)io.data, io.inner.length);
	else if (descriptor_type == USB_DT_CONFIG)
		convert_descriptor_intervals((uint8_t *)io.data, io.inner.length);
}

// Returns desired_altsetting if it fits UDC limits, else the best altsetting that does, or -1 if none.
// The desired_altsetting is returned directly if remapping is disabled or if it has no endpoints.
static int find_best_compatible_altsetting(struct raw_gadget_interface *iface,
					   int desired_interface,
					   int desired_altsetting)
{
	if (!auto_remap_endpoints)
		return desired_altsetting;

	struct raw_gadget_altsetting *desired_alt = &iface->altsettings[desired_altsetting];
	if (desired_alt->interface.bNumEndpoints == 0) {
		// Alt 0 (no endpoints) is usually the idle state; never remap it.
		return desired_altsetting;
	}

	const struct libusb_interface_descriptor *alts =
		device_config_desc[host_device_desc.current_config]
			->interface[desired_interface].altsetting;

	int best_alt = -1;
	int best_packet = -1;

	for (int i = 0; i < iface->num_altsettings; i++) {
		struct raw_gadget_altsetting *alt = &iface->altsettings[i];
		if (alt->interface.bNumEndpoints == 0)
			continue;

		bool fits = true;
		int alt_packet = 0;

		for (int k = 0; k < alt->interface.bNumEndpoints; k++) {
			struct raw_gadget_endpoint *ep = &alt->endpoints[k];
			if (usb_endpoint_type(&ep->endpoint) != USB_ENDPOINT_XFER_ISOC)
				continue;

			uint16_t udc_limit = ep->udc_maxpacket_limit;
			if (!udc_limit)
				continue;

			uint16_t dev_maxp = alts[i].endpoint[k].wMaxPacketSize & 0x7ff;
			if (dev_maxp > udc_limit) {
				fits = false;
				break;
			}
			if (dev_maxp > alt_packet)
				alt_packet = dev_maxp;
		}

		// The gadget only has one packet per microframe. Altsettings of
		// cameras only differ in size, so another one may be better there.
		if (fits && i == desired_altsetting &&
		    !(alt->interface.bInterfaceClass == USB_CLASS_VIDEO &&
		      (alts[i].endpoint[0].wMaxPacketSize & 0x1800)))
			return i;

		if (fits && alt_packet >= best_packet) {
			best_packet = alt_packet;
			best_alt = i;
		}
	}

	return best_alt;
}

// ── Approach 1: declarative per-byte operations ──────────────────────────────
//
// Applies the "operations" array from an injection rule to the packet in-place.
// Operations are applied in order. Offsets are 0-based.
//
// Supported types (size=1 is int8 default, size=2 is int16 LE):
//   negate  { offset [, size] }           – two's-complement negate signed value
//   scale   { offset, factor [, size] }   – multiply by float, clamp to range
//   add     { offset, value  [, size] }   – add signed constant, clamp to range
//   clamp   { offset, min, max [, size] } – clamp signed value to [min, max]
//   xor     { offset, mask }              – XOR byte with mask (integer)
//   swap    { offset, offset_b }          – swap two bytes
//   copy    { offset, dst_offset }        – copy byte to another position
//   set     { offset, value }             – force byte to unsigned value 0-255
//
static void apply_operations(uint8_t *data, int len, const Json::Value &ops)
{
	for (unsigned int i = 0; i < ops.size(); i++) {
		const Json::Value &op = ops[i];
		std::string type = op.get("type", "").asString();
		int offset = op.get("offset", -1).asInt();

		if (type == "negate") {
			if (offset < 0) continue;
			int size = op.get("size", 1).asInt();
			if (size == 2) {
				if (offset + 1 >= len) continue;
				int32_t v = (int32_t)(int16_t)((uint16_t)data[offset] |
				                               ((uint16_t)data[offset + 1] << 8));
				v = -v;
				if (v < -32768) v = -32768;
				if (v > 32767)  v = 32767;
				uint16_t uv = (uint16_t)(int16_t)v;
				data[offset]     = (uint8_t)(uv & 0xFF);
				data[offset + 1] = (uint8_t)(uv >> 8);
			} else {
				if (offset >= len) continue;
				data[offset] = (uint8_t)(-(int8_t)data[offset]);
			}

		} else if (type == "scale") {
			if (offset < 0) continue;
			double factor = op.get("factor", 1.0).asDouble();
			int size = op.get("size", 1).asInt();
			if (size == 2) {
				if (offset + 1 >= len) continue;
				int32_t v = (int32_t)(int16_t)((uint16_t)data[offset] |
				                               ((uint16_t)data[offset + 1] << 8));
				v = (int32_t)(v * factor);
				if (v < -32768) v = -32768;
				if (v > 32767)  v = 32767;
				uint16_t uv = (uint16_t)(int16_t)v;
				data[offset]     = (uint8_t)(uv & 0xFF);
				data[offset + 1] = (uint8_t)(uv >> 8);
			} else {
				if (offset >= len) continue;
				int result = (int)((int8_t)data[offset] * factor);
				result = std::max(-128, std::min(127, result));
				data[offset] = (uint8_t)(int8_t)result;
			}

		} else if (type == "add") {
			if (offset < 0) continue;
			int size = op.get("size", 1).asInt();
			if (size == 2) {
				if (offset + 1 >= len) continue;
				int32_t v = (int32_t)(int16_t)((uint16_t)data[offset] |
				                               ((uint16_t)data[offset + 1] << 8));
				v += op.get("value", 0).asInt();
				if (v < -32768) v = -32768;
				if (v > 32767)  v = 32767;
				uint16_t uv = (uint16_t)(int16_t)v;
				data[offset]     = (uint8_t)(uv & 0xFF);
				data[offset + 1] = (uint8_t)(uv >> 8);
			} else {
				if (offset >= len) continue;
				int result = (int)(int8_t)data[offset] + op.get("value", 0).asInt();
				result = std::max(-128, std::min(127, result));
				data[offset] = (uint8_t)(int8_t)result;
			}

		} else if (type == "clamp") {
			if (offset < 0) continue;
			int size = op.get("size", 1).asInt();
			if (size == 2) {
				if (offset + 1 >= len) continue;
				int32_t v = (int32_t)(int16_t)((uint16_t)data[offset] |
				                               ((uint16_t)data[offset + 1] << 8));
				int min_v = op.get("min", -32768).asInt();
				int max_v = op.get("max",  32767).asInt();
				v = std::max(min_v, std::min(max_v, (int)v));
				uint16_t uv = (uint16_t)(int16_t)v;
				data[offset]     = (uint8_t)(uv & 0xFF);
				data[offset + 1] = (uint8_t)(uv >> 8);
			} else {
				if (offset >= len) continue;
				int min_v = op.get("min", -128).asInt();
				int max_v = op.get("max",  127).asInt();
				int result = std::max(min_v, std::min(max_v, (int)(int8_t)data[offset]));
				data[offset] = (uint8_t)(int8_t)result;
			}

		} else if (type == "xor") {
			if (offset < 0 || offset >= len) continue;
			data[offset] ^= (uint8_t)op.get("mask", 0).asInt();

		} else if (type == "swap") {
			int b = op.get("offset_b", -1).asInt();
			if (offset < 0 || offset >= len) continue;
			if (b < 0 || b >= len) continue;
			uint8_t tmp = data[offset];
			data[offset] = data[b];
			data[b] = tmp;

		} else if (type == "copy") {
			int dst = op.get("dst_offset", -1).asInt();
			if (offset < 0 || offset >= len) continue;
			if (dst < 0 || dst >= len) continue;
			data[dst] = data[offset];

		} else if (type == "set") {
			if (offset < 0 || offset >= len) continue;
			data[offset] = (uint8_t)op.get("value", 0).asInt();

		} else {
			printf("apply_operations: unknown op type '%s'\n", type.c_str());
		}
	}
}

// ── Approach 2: Lua scripting ─────────────────────────────────────────────────
//
// Each unique script_file gets one lua_State loaded on first use, protected
// by a per-state mutex (Lua states are not thread-safe).
//
// The script must export:
//   function transform(data, len)  →  data, new_len
//
// where `data` is a 1-indexed Lua table of byte values (0-255),
// `len` is the original packet length, and the function returns the
// (possibly modified) table and the new length.
//
#ifdef HAVE_LUA
struct LuaRuleState {
	lua_State *L = nullptr;
	std::mutex call_mutex;
};

static std::mutex                          lua_registry_mutex;
static std::map<std::string, LuaRuleState *> lua_states;

static LuaRuleState *get_lua_state(const std::string &script_file)
{
	std::lock_guard<std::mutex> guard(lua_registry_mutex);
	auto it = lua_states.find(script_file);
	if (it != lua_states.end())
		return it->second;

	auto *state = new LuaRuleState();
	state->L = luaL_newstate();
	luaL_openlibs(state->L);
	if (luaL_dofile(state->L, script_file.c_str()) != LUA_OK) {
		fprintf(stderr, "Lua: failed to load '%s': %s\n",
			script_file.c_str(), lua_tostring(state->L, -1));
		lua_close(state->L);
		state->L = nullptr;
	} else {
		printf("Lua: loaded '%s'\n", script_file.c_str());
	}
	lua_states[script_file] = state;
	return state;
}

static bool apply_lua_transform(const std::string &script_file,
				uint8_t *data, int &len)
{
	LuaRuleState *state = get_lua_state(script_file);
	if (!state || !state->L)
		return false;

	std::lock_guard<std::mutex> guard(state->call_mutex);
	lua_State *L = state->L;

	lua_getglobal(L, "transform");
	if (!lua_isfunction(L, -1)) {
		fprintf(stderr, "Lua: '%s' has no 'transform' function\n",
			script_file.c_str());
		lua_pop(L, 1);
		return false;
	}

	// Build 1-indexed Lua table from packet bytes
	lua_newtable(L);
	for (int i = 0; i < len; i++) {
		lua_pushinteger(L, i + 1);
		lua_pushinteger(L, data[i]);
		lua_rawset(L, -3);
	}
	lua_pushinteger(L, len);

	// Call transform(data, len) → data, new_len
	if (lua_pcall(L, 2, 2, 0) != LUA_OK) {
		fprintf(stderr, "Lua: transform error in '%s': %s\n",
			script_file.c_str(), lua_tostring(L, -1));
		lua_pop(L, 1);
		return false;
	}

	// Second return value: new length
	if (!lua_isnumber(L, -1)) {
		fprintf(stderr, "Lua: '%s' transform must return (table, integer)\n",
			script_file.c_str());
		lua_pop(L, 2);
		return false;
	}
	int new_len = (int)lua_tointeger(L, -1);
	lua_pop(L, 1);

	// First return value: modified byte table
	if (!lua_istable(L, -1)) {
		fprintf(stderr, "Lua: '%s' transform must return (table, integer)\n",
			script_file.c_str());
		lua_pop(L, 1);
		return false;
	}
	new_len = std::min(new_len, MAX_TRANSFER_SIZE);
	for (int i = 0; i < new_len; i++) {
		lua_pushinteger(L, i + 1);
		lua_rawget(L, -2);
		data[i] = (uint8_t)(lua_tointeger(L, -1) & 0xFF);
		lua_pop(L, 1);
	}
	lua_pop(L, 1); // pop table

	len = new_len;
	return true;
}
#endif // HAVE_LUA

// Apply the 3-step injection pipeline (pattern+replace, operations, Lua)
// to the transfer buffer.  Returns true if anything was modified.
static bool apply_injection_pipeline(struct usb_raw_transfer_io &io,
				     const Json::Value &rule)
{
	bool modified = false;

	// Step 1: pattern match + replacement
	if (rule.isMember("content_pattern") && rule.isMember("replacement")) {
		Json::Value patterns = rule["content_pattern"];
		std::string replacement_hex = rule["replacement"].asString();
		if (patterns.size() > 0 && !replacement_hex.empty()) {
			std::string data(io.data, io.inner.length);
			std::string replacement = hexToAscii(replacement_hex);
			for (unsigned int j = 0; j < patterns.size(); j++) {
				std::string pattern_hex = patterns[j].asString();
				std::string pattern = hexToAscii(pattern_hex);

				std::string::size_type pos = data.find(pattern);
				while (pos != std::string::npos) {
					if (data.length() - pattern.length() + replacement.length() > 1023)
						break;
					data = data.replace(pos, pattern.length(), replacement);
					printf("Modified from %s to %s at Index %ld\n",
						pattern_hex.c_str(), replacement_hex.c_str(), pos);
					modified = true;
					pos = data.find(pattern, pos + replacement.length());
				}
			}
			if (modified) {
				io.inner.length = data.length();
				for (size_t j = 0; j < data.length(); j++)
					io.data[j] = data[j];
			}
		}
	}

	// Step 2: declarative operations
	if (rule.isMember("operations") && rule["operations"].size() > 0) {
		apply_operations(reinterpret_cast<uint8_t *>(io.data),
				 (int)io.inner.length,
				 rule["operations"]);
		modified = true;
	}

	// Step 3: Lua transform
#ifdef HAVE_LUA
	if (rule.isMember("script_file")) {
		int len = (int)io.inner.length;
		if (apply_lua_transform(rule["script_file"].asString(),
					reinterpret_cast<uint8_t *>(io.data),
					len)) {
			io.inner.length = (__u32)len;
			modified = true;
		}
	}
#endif

	return modified;
}

// ─────────────────────────────────────────────────────────────────────────────

// A field that the rule leaves out matches any value.
static bool rule_matches(const Json::Value &rule, const char *field, int value) {
	return !rule.isMember(field) || hexToDecimal(rule[field]) == value;
}

void injection(struct usb_raw_control_event &event, struct usb_raw_transfer_io &io, int &injection_flags,
	       const std::vector<std::string> &injection_type) {
	for (unsigned int i = 0; i < injection_type.size(); i++) {
		for (unsigned int j = 0; j < injection_config["control"][injection_type[i]].size(); j++) {
			Json::Value rule = injection_config["control"][injection_type[i]][j];
			if (!rule["enable"].asBool())
				continue;

			if (!rule_matches(rule, "bRequestType", event.ctrl.bRequestType) ||
			    !rule_matches(rule, "bRequest", event.ctrl.bRequest) ||
			    !rule_matches(rule, "wValue", event.ctrl.wValue) ||
			    !rule_matches(rule, "wIndex", event.ctrl.wIndex) ||
			    !rule_matches(rule, "wLength", event.ctrl.wLength))
				continue;

			printf("Matched injection rule: %s, index: %d\n", injection_type[i].c_str(), j);
			if (injection_type[i] == "modify") {
				apply_injection_pipeline(io, rule);
				if (!(event.ctrl.bRequestType & USB_DIR_IN))
					event.ctrl.wLength = io.inner.length;
			}
			else if (injection_type[i] == "ignore") {
				printf("Ignore this control transfer\n");
				injection_flags = USB_INJECTION_FLAG_IGNORE;
			}
			else if (injection_type[i] == "stall") {
				injection_flags = USB_INJECTION_FLAG_STALL;
			}
		}
	}
}

void injection(struct usb_raw_transfer_io &io, __u8 device_ep_address, std::string transfer_type) {
	for (unsigned int i = 0; i < injection_config[transfer_type].size(); i++) {
		Json::Value rule = injection_config[transfer_type][i];
		if (!rule["enable"].asBool() ||
		    hexToDecimal(rule["ep_address"]) != device_ep_address)
			continue;

		// Snapshot for before/after logging (copy only incurred when verbose)
		uint32_t orig_len = io.inner.length;
		uint8_t orig_data[MAX_TRANSFER_SIZE];
		if (verbose_level >= 1)
			memcpy(orig_data, io.data, orig_len);

		if (apply_injection_pipeline(io, rule)) {
			if (verbose_level >= 1) {
				printf("Injection[%s EP%02x] before:", transfer_type.c_str(), device_ep_address);
				for (uint32_t j = 0; j < orig_len; j++)
					printf(" %02x", orig_data[j]);
				printf("\n");
				printf("Injection[%s EP%02x] after: ", transfer_type.c_str(), device_ep_address);
				for (uint32_t j = 0; j < io.inner.length; j++)
					printf(" %02x", (uint8_t)io.data[j]);
				printf("\n");
			}
			break;
		}
	}
}

void printData(struct usb_raw_transfer_io io, __u8 bEndpointAddress, std::string transfer_type, std::string dir) {
	printf("Sending data to EP%x(%s_%s):", bEndpointAddress,
		transfer_type.c_str(), dir.c_str());
	for (unsigned int i = 0; i < io.inner.length; i++) {
		printf(" %02hhx", (unsigned)io.data[i]);
	}
	printf("\n");
}

void noop_signal_handler(int) { }

static std::atomic<bool> bus_suspended(false);

// Call after an endpoint transfer failed. If it only came at a bad time, wait
// until it can be repeated, and return true.
static bool wait_to_retry() {
	// EAGAIN: the bus is suspended (dwc2).
	// Others: the host has cleared a halt (dwc3: EPIPE, or ECONNRESET before
	// Linux 5.13; dwc2: EINPROGRESS).
	if (errno != EAGAIN && errno != EPIPE && errno != ECONNRESET && errno != EINPROGRESS)
		return false;

	// Raw Gadget logs each refused transfer as a kernel error, so don't keep
	// trying while the host sleeps.
	do
		usleep(10000);
	while (bus_suspended);
	return true;
}

void *ep_loop_write(void *arg) {
	struct thread_info thread_info = *((struct thread_info*) arg);
	int fd = thread_info.fd;
	int ep_num = thread_info.ep_num;
	struct usb_endpoint_descriptor ep = thread_info.endpoint;
	std::string transfer_type = thread_info.transfer_type;
	std::string dir = thread_info.dir;
	std::deque<usb_raw_transfer_io> *data_queue = thread_info.data_queue;
	std::mutex *data_mutex = thread_info.data_mutex;
	std::atomic<bool> *please_stop = thread_info.please_stop;

	printf("Start writing thread for EP%02x, thread id(%d)\n",
		ep.bEndpointAddress, gettid());

	// Check both per-endpoint flag (interface change) and global flag (device reset)
	while (!*please_stop && !please_stop_eps) {
		assert(ep_num != -1);

		data_mutex->lock();
		if (data_queue->empty()) {
			data_mutex->unlock();
			usleep(100);
			continue;
		}
		struct usb_raw_transfer_io io = data_queue->front();
		data_queue->pop_front();
		data_mutex->unlock();

		if (verbose_level >= 2)
			printData(io, ep.bEndpointAddress, transfer_type, dir);

		if (ep.bEndpointAddress & USB_DIR_IN) {
			int rv = usb_raw_ep_write(fd, (struct usb_raw_ep_io *)&io);
			if (rv < 0 && errno == ESHUTDOWN) {
				printf("EP%x(%s_%s): device likely reset, stopping thread\n",
					ep.bEndpointAddress, transfer_type.c_str(), dir.c_str());
				break;
			}
			if (rv < 0 && errno == EINTR) {
				printf("EP%x(%s_%s): interface likely changing, stopping thread\n",
					ep.bEndpointAddress, transfer_type.c_str(), dir.c_str());
				break;
			}
			if (rv < 0 && (errno == EXDEV || errno == ENODATA || errno == EOVERFLOW)) {
				printf("EP%x(%s_%s): isochronous timing error on write (errno=%d), ignoring transfer\n",
					ep.bEndpointAddress, transfer_type.c_str(), dir.c_str(), errno);
				continue;
			}
			if (rv < 0 && wait_to_retry()) {
				// Not sent, so it has to go before the others.
				data_mutex->lock();
				data_queue->push_front(io);
				data_mutex->unlock();
				continue;
			}
			if (rv < 0) {
				perror("usb_raw_ep_write()");
				exit(EXIT_FAILURE);
			}
			printf("EP%x(%s_%s): wrote %d bytes to host\n", ep.bEndpointAddress,
				transfer_type.c_str(), dir.c_str(), rv);
		}
		else {
			int length = io.inner.length;
			unsigned char *data = new unsigned char[length];
			memcpy(data, io.data, length);

			if ((ep.bmAttributes & USB_ENDPOINT_XFERTYPE_MASK) == USB_ENDPOINT_XFER_ISOC) {
				// Mirror the ISO IN read path: call the dedicated ISO function
				// directly rather than going through the send_data() dispatcher.
				// On success the async callback owns and frees the buffer.
				int rv = send_iso_data(thread_info.device_bEndpointAddress,
						       data, length, USB_REQUEST_TIMEOUT);
				if (rv == LIBUSB_ERROR_NO_DEVICE) {
					delete[] data;
					printf("EP%x(%s_%s): device likely reset, stopping thread\n",
						ep.bEndpointAddress, transfer_type.c_str(), dir.c_str());
					break;
				}
				if (rv != LIBUSB_SUCCESS)
					delete[] data;
			} else {
				int rv = send_data(thread_info.device_bEndpointAddress, ep.bmAttributes,
						   data, length, USB_REQUEST_TIMEOUT, please_stop);
				if (rv == LIBUSB_ERROR_NO_DEVICE) {
					delete[] data;
					printf("EP%x(%s_%s): device likely reset, stopping thread\n",
						ep.bEndpointAddress, transfer_type.c_str(), dir.c_str());
					break;
				}
				delete[] data;
			}
		}
	}

	printf("End writing thread for EP%02x, thread id(%d)\n",
		ep.bEndpointAddress, gettid());
	return NULL;
}

void *ep_loop_read(void *arg) {
	struct thread_info thread_info = *((struct thread_info*) arg);
	int fd = thread_info.fd;
	int ep_num = thread_info.ep_num;
	struct usb_endpoint_descriptor ep = thread_info.endpoint;
	std::string transfer_type = thread_info.transfer_type;
	std::string dir = thread_info.dir;
	std::deque<usb_raw_transfer_io> *data_queue = thread_info.data_queue;
	std::mutex *data_mutex = thread_info.data_mutex;
	std::atomic<bool> *please_stop = thread_info.please_stop;

	// If a device reports on every poll, the IN queue never gets shorter, and
	// each report that waits in it makes all later ones late. So it holds at
	// most 4 ms of interrupt reports, and at least one: the host polls the
	// copy every bInterval ms below high speed, and every 2^(bInterval-1)
	// microframes at high speed.
	size_t in_queue_limit = 32;
	if (usb_endpoint_xfer_int(&ep) && ep.bInterval)
		in_queue_limit = copy_below_high_speed() ? std::max(4 / ep.bInterval, 1) :
				 32 >> std::min(ep.bInterval - 1, 5);

	printf("Start reading thread for EP%02x, thread id(%d)\n",
		ep.bEndpointAddress, gettid());

	// Check both per-endpoint flag (interface change) and global flag (device reset)
	while (!*please_stop && !please_stop_eps) {
		assert(ep_num != -1);
		struct usb_raw_transfer_io io;

		if (ep.bEndpointAddress & USB_DIR_IN) {
			data_mutex->lock();
			bool queue_full = data_queue->size() >= in_queue_limit;
			data_mutex->unlock();
			if (queue_full) {
				usleep(200);
				continue;
			}

			if ((ep.bmAttributes & USB_ENDPOINT_XFERTYPE_MASK) == USB_ENDPOINT_XFER_ISOC) {
				struct iso_batch_result batch;
				int rv = receive_iso_data_batched(thread_info.device_bEndpointAddress,
								usb_endpoint_maxp(&ep),
								&batch, iso_batch_size, USB_REQUEST_TIMEOUT);
				if (rv == LIBUSB_ERROR_NO_DEVICE) {
					printf("EP%x(%s_%s): device likely reset, stopping thread\n",
						ep.bEndpointAddress, transfer_type.c_str(), dir.c_str());
					break;
				}

				if (rv != LIBUSB_SUCCESS || !batch.success) {
					if (batch.buffer)
						delete[] batch.buffer;
					continue;
				}

				int packets_enqueued = 0;
				for (int i = 0; i < batch.num_packets; i++) {
					if (batch.packets[i].status != LIBUSB_TRANSFER_COMPLETED) {
						if (verbose_level > 1)
							printf("EP%x(%s_%s): packet %d status %d, skipping\n",
								ep.bEndpointAddress, transfer_type.c_str(),
								dir.c_str(), i, batch.packets[i].status);
						continue;
					}
					if (batch.packets[i].actual_length <= 0)
						continue;

					memcpy(io.data, batch.packets[i].data, batch.packets[i].actual_length);
					io.inner.ep = ep_num;
					io.inner.flags = 0;
					io.inner.length = batch.packets[i].actual_length;

					if (injection_enabled)
						injection(io, thread_info.device_bEndpointAddress, transfer_type);

					data_mutex->lock();
					data_queue->push_back(io);
					data_mutex->unlock();
					packets_enqueued++;
				}
				if (verbose_level)
					printf("EP%x(%s_%s): enqueued %d/%d packets (%d bytes total)\n",
						ep.bEndpointAddress, transfer_type.c_str(), dir.c_str(),
						packets_enqueued, batch.num_packets, batch.total_length);

				if (batch.buffer)
					delete[] batch.buffer;
			}
			else {
				// Non-isochronous: use original single-packet path
				unsigned char *data = NULL;
				int nbytes = -1;

				int rv = receive_data(thread_info.device_bEndpointAddress, ep.bmAttributes,
							usb_endpoint_maxp(&ep),
							&data, &nbytes, USB_REQUEST_TIMEOUT);
				if (rv == LIBUSB_ERROR_NO_DEVICE) {
					printf("EP%x(%s_%s): device likely reset, stopping thread\n",
						ep.bEndpointAddress, transfer_type.c_str(), dir.c_str());
					if (data)
						delete[] data;
					break;
				}

				// A timeout on an idle endpoint also leaves nbytes at 0.
				// Only a successful transfer is a real zero-length packet.
				// Forwarding a timeout would send the host a packet the
				// device never sent.
				if (rv == LIBUSB_SUCCESS || nbytes > 0) {
					memcpy(io.data, data, nbytes);
					io.inner.ep = ep_num;
					io.inner.flags = 0;
					io.inner.length = nbytes;

					if (injection_enabled)
						injection(io, thread_info.device_bEndpointAddress, transfer_type);

					data_mutex->lock();
					data_queue->push_back(io);
					data_mutex->unlock();
					if (verbose_level)
						printf("EP%x(%s_%s): enqueued %d bytes to queue\n", ep.bEndpointAddress,
								transfer_type.c_str(), dir.c_str(), nbytes);
				}

				if (data)
					delete[] data;
			}
		}
		else {
			// Stop reading while the device is behind, so that the host
			// gets NAKed instead of the queue growing without limit.
			if ((ep.bmAttributes & USB_ENDPOINT_XFERTYPE_MASK) != USB_ENDPOINT_XFER_ISOC) {
				data_mutex->lock();
				bool queue_full = data_queue->size() >= 32;
				data_mutex->unlock();
				if (queue_full) {
					usleep(200);
					continue;
				}
			}

			io.inner.ep = ep_num;
			io.inner.flags = 0;
			// For ISO OUT, limit the buffer to one packet (wMaxPacketSize).
			// Passing a larger buffer (e.g. 4096) causes musb-hdrc to report
			// req->actual = req->length instead of the real frame size, which
			// then triggers EMSGSIZE (-90) when forwarding to the physical device.
			//
			// Do the same for interrupt and bulk OUT. A UDC completes an OUT
			// request only on a short packet or a full buffer, so a transfer
			// that ends on a full packet would wait in a 4096-byte request
			// until the rest of the buffer filled. A host that sends one report or one disk
			// block and then waits for the device to answer would hang.
			io.inner.length = usb_endpoint_maxp(&ep);
			// The gadget runs at high speed at most, where bulk packets are at
			// most 512 bytes, but a SuperSpeed device's descriptor says 1024.
			if ((ep.bmAttributes & USB_ENDPOINT_XFERTYPE_MASK) == USB_ENDPOINT_XFER_BULK &&
			    io.inner.length > 512)
				io.inner.length = 512;

			int rv = usb_raw_ep_read(fd, (struct usb_raw_ep_io *)&io);
			if (rv < 0 && errno == ESHUTDOWN) {
				printf("EP%x(%s_%s): device likely reset, stopping thread\n",
					ep.bEndpointAddress, transfer_type.c_str(), dir.c_str());
				break;
			}
			if (rv < 0 && errno == EINTR) {
				printf("EP%x(%s_%s): interface likely changing, stopping thread\n",
					ep.bEndpointAddress, transfer_type.c_str(), dir.c_str());
				break;
			}
			if (rv < 0 && (errno == EXDEV || errno == ENODATA || errno == EOVERFLOW)) {
				if (verbose_level)
					printf("EP%x(%s_%s): isochronous timing error on read (errno=%d), continuing\n",
						ep.bEndpointAddress, transfer_type.c_str(), dir.c_str(), errno);
				continue;
			}
			if (rv < 0 && wait_to_retry())
				continue;
			if (rv < 0) {
				perror("usb_raw_ep_read()");
				exit(EXIT_FAILURE);
			}
			printf("EP%x(%s_%s): read %d bytes from host\n", ep.bEndpointAddress,
					transfer_type.c_str(), dir.c_str(), rv);
			io.inner.length = rv;

			if (injection_enabled)
				injection(io, thread_info.device_bEndpointAddress, transfer_type);

			data_mutex->lock();
			data_queue->push_back(io);
			data_mutex->unlock();
			if (verbose_level)
				printf("EP%x(%s_%s): enqueued %d bytes to queue\n", ep.bEndpointAddress,
						transfer_type.c_str(), dir.c_str(), rv);
		}
	}

	printf("End reading thread for EP%02x, thread id(%d)\n",
		ep.bEndpointAddress, gettid());
	return NULL;
}

// Returns false if the UDC refused an endpoint.
static bool enable_eps(int fd, int config, int interface, int altsetting) {
	struct raw_gadget_altsetting *alt = &host_device_desc.configs[config]
					.interfaces[interface].altsettings[altsetting];
	bool all_enabled = true;

	printf("Activating %d endpoints on interface %d\n", (int)alt->interface.bNumEndpoints, interface);

	for (int i = 0; i < alt->interface.bNumEndpoints; i++) {
		struct raw_gadget_endpoint *ep = &alt->endpoints[i];

		// Raw Gadget refuses endpoints of size 0, and no data can go through
		// them. Bluetooth adapters have some in altsetting 0.
		if (!usb_endpoint_maxp(&ep->endpoint))
			continue;

		int addr = usb_endpoint_num(&ep->endpoint);
		assert(addr != 0);

		ep->thread_info.fd = fd;
		ep->thread_info.endpoint = ep->endpoint;
		ep->thread_info.endpoint.bInterval = copy_interval(&ep->endpoint);
		if (ep->thread_info.endpoint.bInterval != ep->endpoint.bInterval)
			printf("Converting bInterval %d -> %d for the copy\n",
				ep->endpoint.bInterval, ep->thread_info.endpoint.bInterval);
		ep->thread_info.device_bEndpointAddress = ep->device_bEndpointAddress;
		ep->thread_info.data_queue = new std::deque<usb_raw_transfer_io>;
		ep->thread_info.data_mutex = new std::mutex;
		ep->thread_info.please_stop = new std::atomic<bool>(false);

		switch (usb_endpoint_type(&ep->endpoint)) {
		case USB_ENDPOINT_XFER_ISOC:
			ep->thread_info.transfer_type = "isoc";
			break;
		case USB_ENDPOINT_XFER_BULK:
			ep->thread_info.transfer_type = "bulk";
			break;
		case USB_ENDPOINT_XFER_INT:
			ep->thread_info.transfer_type = "int";
			break;
		default:
			printf("transfer_type %d is invalid\n", usb_endpoint_type(&ep->endpoint));
			assert(false);
		}

		if (usb_endpoint_dir_in(&ep->endpoint))
			ep->thread_info.dir = "in";
		else
			ep->thread_info.dir = "out";

		ep->thread_info.ep_num = usb_raw_ep_enable(fd, &ep->thread_info.endpoint);
		printf("%s_%s: addr = %u, ep = #%d\n",
			ep->thread_info.transfer_type.c_str(),
			ep->thread_info.dir.c_str(),
			addr, ep->thread_info.ep_num);

		if (ep->thread_info.ep_num < 0) {
			printf("[Warning] The UDC refused endpoint 0x%02x (interface %d, alt %d)%s\n",
				ep->device_bEndpointAddress, alt->interface.bInterfaceNumber,
				alt->interface.bAlternateSetting,
				auto_remap_endpoints ? "" : ", try --auto_remap_endpoints");
			all_enabled = false;
		}
	}

	return all_enabled;
}

void process_eps(int config, int interface, int altsetting) {
	struct raw_gadget_altsetting *alt = &host_device_desc.configs[config]
					.interfaces[interface].altsettings[altsetting];

	for (int i = 0; i < alt->interface.bNumEndpoints; i++) {
		struct raw_gadget_endpoint *ep = &alt->endpoints[i];
		if (ep->thread_info.ep_num < 0)
			continue;

		if (verbose_level)
			printf("Creating thread for EP%02x\n",
				ep->thread_info.endpoint.bEndpointAddress);
		pthread_create(&ep->thread_read, 0,
			ep_loop_read, (void *)&ep->thread_info);
		pthread_create(&ep->thread_write, 0,
			ep_loop_write, (void *)&ep->thread_info);
	}

	usleep(10000); // Give threads time to spawn.
	printf("process_eps done\n");
}

// Repeats the signal, because one that comes just before ioctl() interrupts
// nothing.
static int stop_thread(pthread_t thread) {
	int rv;

	while ((rv = pthread_tryjoin_np(thread, NULL)) == EBUSY) {
		pthread_kill(thread, SIGUSR1);
		usleep(1000);
	}
	return rv;
}

void terminate_eps(int fd, int config, int interface, int altsetting) {
	struct raw_gadget_altsetting *alt = &host_device_desc.configs[config]
					.interfaces[interface].altsettings[altsetting];

	// Phase 1: Signal all threads to stop and interrupt blocking calls.
	// Set per-endpoint stop flags (not global - only affects this interface's threads).
	// Send SIGUSR1 to interrupt threads blocked on Raw Gadget ioctls.
	// The threads have a no-op handler for this signal, so the ioctl gets
	// interrupted with no other side-effects. Libusb transfer handling
	// does not get interrupted directly and instead times out.
	for (int i = 0; i < alt->interface.bNumEndpoints; i++) {
		struct raw_gadget_endpoint *ep = &alt->endpoints[i];
		if (ep->thread_info.please_stop)
			*ep->thread_info.please_stop = true;
		if (ep->thread_read)
			pthread_kill(ep->thread_read, SIGUSR1);
		if (ep->thread_write)
			pthread_kill(ep->thread_write, SIGUSR1);
	}

	// Phase 2: Wait for all threads to exit.
	for (int i = 0; i < alt->interface.bNumEndpoints; i++) {
		struct raw_gadget_endpoint *ep = &alt->endpoints[i];
		if (ep->thread_read && stop_thread(ep->thread_read))
			fprintf(stderr, "Error join thread_read\n");
		if (ep->thread_write && stop_thread(ep->thread_write))
			fprintf(stderr, "Error join thread_write\n");
		ep->thread_read = 0;
		ep->thread_write = 0;
	}

	// Phase 3: Clean up resources after all threads have exited.
	for (int i = 0; i < alt->interface.bNumEndpoints; i++) {
		struct raw_gadget_endpoint *ep = &alt->endpoints[i];
		if (ep->thread_info.ep_num >= 0)
			usb_raw_ep_disable(fd, ep->thread_info.ep_num);
		ep->thread_info.ep_num = -1;

		delete ep->thread_info.data_queue;
		delete ep->thread_info.data_mutex;
		delete ep->thread_info.please_stop;
		ep->thread_info.data_queue = nullptr;
		ep->thread_info.data_mutex = nullptr;
		ep->thread_info.please_stop = nullptr;
	}
}

void ep0_loop(int fd) {
	bool set_configuration_done_once = false;

	// Set a no-op handler for SIGUSR1. Sending this signal to an endpoint
	// thread will thus interrupt a blocking ioctl call without other
	// side-effects. The threads can't set it, as they may be stopped
	// before they have run.
	signal(SIGUSR1, noop_signal_handler);

	printf("Start for EP0, thread id(%d)\n", gettid());

	if (verbose_level)
		print_eps_info(fd);

	while (!please_stop_ep0) {
		struct usb_raw_control_event event;
		event.inner.type = 0;
		event.inner.length = sizeof(event.ctrl);

		usb_raw_event_fetch(fd, (struct usb_raw_event *)&event);
		log_event((struct usb_raw_event *)&event);
		bus_suspended = event.inner.type == USB_RAW_EVENT_SUSPEND;

		if (event.inner.length == 4294967295) {
			printf("End for EP0, thread id(%d)\n", gettid());
			return;
		}

		// Normally, we would only need to check for USB_RAW_EVENT_RESET to handle a reset event.
		// However, dwc2 is buggy and it reports a disconnect event instead of a reset.
		if (event.inner.type == USB_RAW_EVENT_RESET || event.inner.type == USB_RAW_EVENT_DISCONNECT) {
			printf("Resetting device\n");
			// Normally, we would need to stop endpoint threads first and only then
			// reset the device. However, libusb does not allow interrupting queued
			// requests submitted via sync I/O. Thus, we reset the proxied device to
			// force libusb to interrupt the requests and allow the endpoint threads
			// to exit on please_stop_eps checks.
			if (set_configuration_done_once)
				please_stop_eps = true;
			reset_device();
			if (set_configuration_done_once) {
				struct raw_gadget_config *config = &host_device_desc.configs[host_device_desc.current_config];
				printf("Stopping endpoint threads\n");
				for (int i = 0; i < config->config.bNumInterfaces; i++) {
					struct raw_gadget_interface *iface = &config->interfaces[i];
					int interface_num = iface->altsettings[iface->current_altsetting]
						.interface.bInterfaceNumber;
					terminate_eps(fd, host_device_desc.current_config, i,
							iface->current_altsetting);
					release_interface(interface_num);
					iface->current_altsetting = 0;
				}
				printf("Endpoint threads stopped\n");
				please_stop_eps = false;
				host_device_desc.current_config = 0;
				set_configuration_done_once = false;
			}
			continue;
		}

		if (event.inner.type != USB_RAW_EVENT_CONTROL)
			continue;

		// Zeroed, because the host may send less data than wLength says, and the
		// device must not get old stack contents instead.
		struct usb_raw_transfer_io io = {};

		// The host sets wLength, up to 65535, but io.data holds 4096 bytes,
		// which is also libusb's limit for control transfers.
		if (event.ctrl.wLength > sizeof(io.data)) {
			printf("[Warning] Control request is too long, wLength(%d), stalling\n",
				event.ctrl.wLength);
			usb_raw_ep0_stall(fd);
			continue;
		}

		io.inner.ep = 0;
		io.inner.flags = 0;
		io.inner.length = event.ctrl.wLength;

		int injection_flags = USB_INJECTION_FLAG_NONE;
		int nbytes = 0;
		int result = 0;
		unsigned char *control_data = (unsigned char *)io.data;

		// For endpoint-directed class requests, translate the gadget-side
		// endpoint address in wIndex to the physical device's address.
		if ((event.ctrl.bRequestType & USB_RECIP_MASK) == USB_RECIP_ENDPOINT) {
			uint16_t device_ep = remap_endpoint_for_device(event.ctrl.wIndex & 0xff);
			if (device_ep != (event.ctrl.wIndex & 0xff)) {
				printf("ep0: remapping wIndex endpoint 0x%02x -> 0x%02x\n",
					event.ctrl.wIndex & 0xff, device_ep);
				event.ctrl.wIndex = (event.ctrl.wIndex & 0xff00) | device_ep;
			}
		}

		int rv = -1;
		// Raw Gadget treats an IN request without data as an OUT one.
		bool in = (event.ctrl.bRequestType & USB_DIR_IN) && event.ctrl.wLength;

		// Before the device gets the request, and before the data of an OUT
		// request is read, as that acks it.
		if (injection_enabled)
			injection(event, io, injection_flags, {"ignore", "stall"});
		if (injection_flags == USB_INJECTION_FLAG_STALL) {
			usb_raw_ep0_stall(fd);
			continue;
		}
		if (injection_flags == USB_INJECTION_FLAG_IGNORE) {
			// Raw Gadget refuses all later requests until this one is
			// answered. So ack it, or reply without data.
			if (in) {
				io.inner.length = 0;
				usb_raw_ep0_write(fd, (struct usb_raw_ep_io *)&io);
			}
			else
				usb_raw_ep0_read(fd, (struct usb_raw_ep_io *)&io);
			continue;
		}

		if (in) {
			result = control_request(&event.ctrl, &nbytes, &control_data, USB_REQUEST_TIMEOUT);
			if (result == 0) {
				io.inner.length = nbytes;

				if (injection_enabled)
					injection(event, io, injection_flags, {"modify"});
				// A rule may have made the answer longer than what the host asked for.
				if (io.inner.length > event.ctrl.wLength)
					io.inner.length = event.ctrl.wLength;

				maybe_override_descriptor(&event.ctrl, io);
				clamp_uvc_probe_commit(&event.ctrl, io);

				// Some UDCs require bMaxPacketSize0 to be at least 64.
				// Ideally, the information about UDC limitations needs to be
				// exposed by Raw Gadget, but this is not implemented at the moment;
				// see https://github.com/xairy/raw-gadget/issues/41.
				if (bmaxpacketsize0_must_greater_than_64 &&
				    (event.ctrl.bRequestType & USB_TYPE_MASK) == USB_TYPE_STANDARD &&
				    event.ctrl.bRequest == USB_REQ_GET_DESCRIPTOR &&
				    (event.ctrl.wValue >> 8) == USB_DT_DEVICE) {
					struct usb_device_descriptor *dev = (struct usb_device_descriptor *)&io.data;
					if (dev->bMaxPacketSize0 < 64)
						dev->bMaxPacketSize0 = 64;
				}

				if (verbose_level >= 2)
					printData(io, 0x00, "control", "in");

				// A reply shorter than wLength must end on a short packet.
				// This makes the UDC add an empty one if the last one is full.
				// A reply without data is a short packet already.
				if (io.inner.length && io.inner.length < event.ctrl.wLength)
					io.inner.flags = USB_RAW_IO_FLAGS_ZERO;

				rv = usb_raw_ep0_write(fd, (struct usb_raw_ep_io *)&io);
				if (rv < 0)
					printf("ep0: ack failed: %d\n", rv);
				else
					printf("ep0: transferred %d bytes (in)\n", rv);
			}
			else {
				usb_raw_ep0_stall(fd);
				continue;
			}
		}
		else {
			if ((event.ctrl.bRequestType & USB_TYPE_MASK) == USB_TYPE_STANDARD &&
					event.ctrl.bRequest == USB_REQ_SET_CONFIGURATION) {
				int desired_config = -1;
				for (int i = 0; i < host_device_desc.device.bNumConfigurations; i++) {
					if (host_device_desc.configs[i].config.bConfigurationValue == event.ctrl.wValue) {
						desired_config = i;
						break;
					}
				}
				if (desired_config < 0) {
					printf("[Warning] Skip changing configuration, wValue(%d) is invalid\n", event.ctrl.wValue);
					usb_raw_ep0_stall(fd);
					continue;
				}

				struct raw_gadget_config *config = &host_device_desc.configs[desired_config];

				if (set_configuration_done_once) { // Need to stop all threads for eps and cleanup
					printf("Changing configuration\n");
					struct raw_gadget_config *old = &host_device_desc.configs[host_device_desc.current_config];
					for (int i = 0; i < old->config.bNumInterfaces; i++) {
						struct raw_gadget_interface *iface = &old->interfaces[i];
						int interface_num = iface->altsettings[iface->current_altsetting]
							.interface.bInterfaceNumber;
						terminate_eps(fd, host_device_desc.current_config, i,
								iface->current_altsetting);
						release_interface(interface_num);
					}
				}

				usb_raw_configure(fd);
				set_configuration(config->config.bConfigurationValue);
				host_device_desc.current_config = desired_config;

				for (int i = 0; i < config->config.bNumInterfaces; i++) {
					struct raw_gadget_interface *iface = &config->interfaces[i];
					iface->current_altsetting = 0;
					int interface_num = iface->altsettings[0].interface.bInterfaceNumber;
					claim_interface(interface_num);
					enable_eps(fd, desired_config, i, 0);
					process_eps(desired_config, i, 0);
				}

				set_configuration_done_once = true;

				// Ack request after spawning endpoint threads.
				rv = usb_raw_ep0_read(fd, (struct usb_raw_ep_io *)&io);
				if (rv < 0)
					printf("ep0: ack failed: %d\n", rv);
				else
					printf("ep0: request acked\n");
			}
			else if ((event.ctrl.bRequestType & USB_TYPE_MASK) == USB_TYPE_STANDARD &&
					event.ctrl.bRequest == USB_REQ_SET_INTERFACE) {
				struct raw_gadget_config *config =
					&host_device_desc.configs[host_device_desc.current_config];

				int desired_interface = -1;
				for (int i = 0; i < config->config.bNumInterfaces; i++) {
					if (config->interfaces[i].altsettings[0].interface.bInterfaceNumber ==
							event.ctrl.wIndex) {
						desired_interface = i;
						break;
					}
				}
				if (desired_interface < 0) {
					printf("[Warning] Skip changing interface, wIndex(%d) is invalid\n", event.ctrl.wIndex);
					usb_raw_ep0_stall(fd);
					continue;
				}

				struct raw_gadget_interface *iface = &config->interfaces[desired_interface];

				int desired_altsetting = -1;
				for (int i = 0; i < iface->num_altsettings; i++) {
					if (iface->altsettings[i].interface.bAlternateSetting == event.ctrl.wValue) {
						desired_altsetting = i;
						break;
					}
				}
				if (desired_altsetting < 0) {
					printf("[Warning] Skip changing alt_setting, wValue(%d) is invalid\n", event.ctrl.wValue);
					usb_raw_ep0_stall(fd);
					continue;
				}

				int effective_altsetting = find_best_compatible_altsetting(
					iface, desired_interface, desired_altsetting);

				if (effective_altsetting < 0) {
					printf("[Warning] No compatible altsetting for interface %d, stalling\n",
						iface->altsettings[desired_altsetting].interface.bInterfaceNumber);
					usb_raw_ep0_stall(fd);
					continue;
				}

				if (effective_altsetting != desired_altsetting) {
					printf("[Warning] Altsetting %d exceeds UDC limit; using %d instead\n",
						iface->altsettings[desired_altsetting].interface.bAlternateSetting,
						iface->altsettings[effective_altsetting].interface.bAlternateSetting);
				}

				struct raw_gadget_altsetting *alt = &iface->altsettings[effective_altsetting];

				if (effective_altsetting == iface->current_altsetting) {
					printf("Interface/altsetting already set\n");
					// But lets propagate the request to the device.
					set_interface_alt_setting(alt->interface.bInterfaceNumber,
						alt->interface.bAlternateSetting);
				}
				else {
					printf("Changing interface/altsetting\n");
					int current_config = host_device_desc.current_config;
					terminate_eps(fd, current_config, desired_interface,
							iface->current_altsetting);

					// As after SET_CONFIGURATION, altsetting 0 works without
					// the endpoints that the UDC refuses.
					if (!enable_eps(fd, current_config, desired_interface, effective_altsetting) &&
					    alt->interface.bAlternateSetting != 0) {
						// After a stall, the old altsetting is still the current one.
						terminate_eps(fd, current_config, desired_interface,
								effective_altsetting);
						enable_eps(fd, current_config, desired_interface,
								iface->current_altsetting);
						process_eps(current_config, desired_interface,
								iface->current_altsetting);
						usb_raw_ep0_stall(fd);
						continue;
					}

					set_interface_alt_setting(alt->interface.bInterfaceNumber,
						alt->interface.bAlternateSetting);
					iface->current_altsetting = effective_altsetting;
					process_eps(current_config, desired_interface, effective_altsetting);
				}

				// Ack request after spawning endpoint threads.
				rv = usb_raw_ep0_read(fd, (struct usb_raw_ep_io *)&io);
				if (rv < 0)
					printf("ep0: ack failed: %d\n", rv);
				else
					printf("ep0: request acked\n");
			}
			else {
				if (event.ctrl.wLength == 0) {
					if (injection_enabled)
						injection(event, io, injection_flags, {"modify"});

					// For 0-length request, we can ack or stall the request via
					// Raw Gadget, depending on what the proxied device does.

					if (verbose_level >= 2)
						printData(io, 0x00, "control", "out");

					result = control_request(&event.ctrl, &nbytes, &control_data, USB_REQUEST_TIMEOUT);
					if (result == 0) {
						// Ack the request.
						rv = usb_raw_ep0_read(fd, (struct usb_raw_ep_io *)&io);
						if (rv < 0)
							printf("ep0: ack failed: %d\n", rv);
						else
							printf("ep0: request acked\n");
					}
					else {
						// Stall the request.
						usb_raw_ep0_stall(fd);
						continue;
					}
				}
				else {
					// For non-0-length requests, we cannot retrieve the request data
					// without acking the request due to the Gadget subsystem limitations.
					// Thus, we cannot stall such request for the host even if the proxied
					// device stalls. This is not ideal but seems to work fine in practice.

					// Retrieve data for sending request to proxied device
					// (and ack the request).
					rv = usb_raw_ep0_read(fd, (struct usb_raw_ep_io *)&io);
					if (rv < 0) {
						printf("ep0: ack failed: %d\n", rv);
						continue;
					}

					// Not earlier: a rule changes the data that the host sent.
					if (injection_enabled)
						injection(event, io, injection_flags, {"modify"});

					if (verbose_level >= 2)
						printData(io, 0x00, "control", "out");

					clamp_uvc_probe_commit(&event.ctrl, io);

					result = control_request(&event.ctrl, &nbytes, &control_data, USB_REQUEST_TIMEOUT);
					if (result == 0) {
						printf("ep0: transferred %d bytes (out)\n", rv);
					}
				}
			}
		}
	}

	printf("End for EP0, thread id(%d)\n", gettid());
}
