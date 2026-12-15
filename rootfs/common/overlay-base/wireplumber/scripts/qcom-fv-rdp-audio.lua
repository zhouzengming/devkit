-- SPDX-License-Identifier: MIT
--
-- Qualcomm FV01 / FV04 Remote RDP Virtual Audio & Zero-Pop Onboard Policy
--
-- Goals:
-- 1. Provide a dedicated virtual PipeWire sink ("RDP Remote Audio",
--    node.name = "qcom_fv_rdp_sink") for GNOME Remote Desktop sessions so
--    desktop audio streams back to the remote RDP client PC over
--    [RDP.AUDIO_PLAYBACK] without waking or playing out of the board's
--    physical 3.5mm WCD9385 headphone jack.
-- 2. On remote RDP / seatless sessions (launched under WirePlumber's
--    'headless-rdp' profile when the user has no local physical seat0 GUI
--    session), keep alsa_card.platform-sound* in the "off" profile at login so
--    WCD9385 HPHL/HPHR + Class-H charge pump stay completely powered off
--    (0 clicks on RDP login and 0 clicks on RDP logout), while preserving
--    Built-in Audio ports in GNOME Sound Settings / Quick Settings so the user
--    can manually switch to "3.5mm Headphones / Line-Out" or "HDMI Output" at
--    any time.
-- 3. If the user manually selects onboard audio during a remote RDP session
--    and later switches Output Device back to "RDP Remote Audio", return
--    alsa_card.platform-sound* to "off" so WCD9385 powers down cleanly.
-- 4. Scope gnome-remote-desktop-daemon's GRD::RDP::AUDIO_PLAYBACK capture
--    streams strictly to qcom_fv_rdp_sink so GRD never forces physical
--    alsa_output.* / bluez_output.* sinks into continuous RUNNING state.

local raw_args = ...
local args = (raw_args and raw_args:parse (1)) or {}

local cutils = require ("common-utils")
local lutils = require ("linking-utils")
local nutils = require ("node-utils")
local log = Log.open_topic ("s-qcom-fv-rdp-audio")

local RDP_SINK_NAME = "qcom_fv_rdp_sink"
local RDP_SINK_DESC = "RDP Remote Audio"

local is_headless = (args ["headless"] == true or args ["headless"] == "true")
local rdp_sink_node = nil
local grd_clients = {}
local initial_profile_handled = {}
local active_usb_sinks = {}
local active_usb_sources = {}
local usb_sink_manual_override = false
local usb_source_manual_override = false

local function isPlatformSoundCard (dev_name)
  return dev_name ~= nil and dev_name:find ("^alsa_card%.platform%-sound") ~= nil
end

local function isPlatformSoundNode (node_name)
  return node_name ~= nil and (
      node_name:find ("^alsa_output%.platform%-sound") ~= nil or
      node_name:find ("^alsa_input%.platform%-sound") ~= nil)
end

local function isUsbOutputNode (node_name)
  return node_name ~= nil and node_name:find ("^alsa_output%.usb%-") ~= nil
end

local function isUsbInputNode (node_name)
  return node_name ~= nil and node_name:find ("^alsa_input%.usb%-") ~= nil
end

local function hasAnyEntry (tbl)
  for _ in pairs (tbl) do
    return true
  end
  return false
end

local function hasActiveGrdClient ()
  for _ in pairs (grd_clients) do
    return true
  end
  return false
end

local function ensureRdpSink ()
  if rdp_sink_node ~= nil then
    return
  end

  log:info ("Creating virtual RDP audio sink: " .. RDP_SINK_NAME)
  local rdp_prio = is_headless and 1500 or 900
  local props = {
    ["node.name"] = RDP_SINK_NAME,
    ["node.description"] = RDP_SINK_DESC,
    ["node.nick"] = RDP_SINK_DESC,
    ["device.icon-name"] = "audio-speakers",
    ["media.class"] = "Audio/Sink",
    ["factory.name"] = "support.null-audio-sink",
    ["node.virtual"] = "true",
    ["monitor.channel-volumes"] = "true",
    ["audio.rate"] = 48000,
    ["audio.channels"] = 2,
    ["audio.position"] = "FL,FR",
    ["priority.driver"] = rdp_prio,
    ["priority.session"] = rdp_prio,
  }

  rdp_sink_node = LocalNode ("adapter", props)
  rdp_sink_node:activate (Feature.Proxy.BOUND)
end

local function updateRdpSinkLifecycle ()
  if is_headless or hasActiveGrdClient () then
    ensureRdpSink ()
  elseif rdp_sink_node ~= nil then
    log:info ("Removing virtual RDP audio sink (local seat0 session with no active GRD client)")
    rdp_sink_node = nil
  end
end

local function setPlatformSoundProfileOff (source)
  local device_om = source:call ("get-object-manager", "device")
  if not device_om then
    return
  end

  for device in device_om:iterate () do
    local dev_name = device.properties and device.properties ["device.name"]
    if isPlatformSoundCard (dev_name) then
      local already_off = false
      for p in device:iterate_params ("Profile") do
        local active = cutils.parseParam (p, "Profile")
        if active and (active.name == "off" or tonumber (active.index) == 0) then
          already_off = true
          break
        end
      end

      if not already_off then
        for p in device:iterate_params ("EnumProfile") do
          local profile = cutils.parseParam (p, "EnumProfile")
          if profile and profile.name == "off" then
            local param = Pod.Object {
              "Spa:Pod:Object:Param:Profile", "Profile",
              index = tonumber (profile.index),
            }
            log:info (device, "RDP Remote Audio re-selected; setting "
                .. dev_name .. " profile back to off")
            device:set_param ("Profile", param)
            break
          end
        end
      end
    end
  end
end

-- Track gnome-remote-desktop-daemon PipeWire clients so local seat0 sessions
-- that also accept an incoming RDP screen-sharing connection get RDP Remote Audio.
local grd_clients_om = ObjectManager {
  Interest {
    type = "client",
    Constraint { "application.process.binary", "=", "gnome-remote-desktop-daemon", type = "pw" },
  },
}

grd_clients_om:connect ("object-added", function (_, client)
  local cid = client ["bound-id"] or client.id
  grd_clients [cid] = true
  updateRdpSinkLifecycle ()
end)

grd_clients_om:connect ("object-removed", function (_, client)
  local cid = client ["bound-id"] or client.id
  grd_clients [cid] = nil
  updateRdpSinkLifecycle ()
end)

grd_clients_om:activate ()
updateRdpSinkLifecycle ()

-- 1. Remote RDP / seatless startup: keep onboard SoC card in "off" profile
--    initially so WCD9385 HPHL/HPHR PA never powers up on RDP password login.
SimpleEventHook {
  name = "device/qcom-fv-headless-initial-off",
  before = {
    "device/find-stored-profile",
    "device/find-preferred-profile",
    "device/find-best-profile",
  },
  interests = {
    EventInterest {
      Constraint { "event.type", "=", "select-profile" },
    },
  },
  execute = function (event)
    if not is_headless then
      return
    end

    local device = event:get_subject ()
    local dev_name = device and device.properties and device.properties ["device.name"]
    if not isPlatformSoundCard (dev_name) then
      return
    end

    if initial_profile_handled [dev_name] then
      return
    end
    initial_profile_handled [dev_name] = true

    ensureRdpSink ()

    for p in device:iterate_params ("EnumProfile") do
      local profile = cutils.parseParam (p, "EnumProfile")
      if profile and profile.name == "off" then
        log:info (device, "Remote RDP session startup: selecting initial 'off' profile for "
            .. dev_name)
        event:set_data ("selected-profile", profile)
        return
      end
    end
  end,
}:register ()

-- 2. Remote RDP / seatless startup: clear any stale configured onboard sink on
--    the first select-default-node pass without pinning default.configured.audio.sink
--    to qcom_fv_rdp_sink (so hotplugged USB 2000 / Bluetooth 2010 headsets can
--    auto-switch cleanly above qcom_fv_rdp_sink 1500).
local initial_default_sink_checked = false
SimpleEventHook {
  name = "default-nodes/qcom-fv-headless-default-rdp",
  before = {
    "default-nodes/find-selected-default-node",
    "default-nodes/find-stored-default-node",
    "default-nodes/find-best-default-node",
  },
  interests = {
    EventInterest {
      Constraint { "event.type", "=", "select-default-node" },
      Constraint { "default-node.type", "=", "audio.sink" },
    },
  },
  execute = function (event)
    if not is_headless or initial_default_sink_checked then
      return
    end

    local available_nodes = event:get_data ("available-nodes")
    available_nodes = available_nodes and available_nodes:parse ()
    if not available_nodes then
      return
    end

    local rdp_ready = false
    for _, node_props in ipairs (available_nodes) do
      if node_props ["node.name"] == RDP_SINK_NAME then
        rdp_ready = true
        break
      end
    end
    if not rdp_ready then
      return
    end

    initial_default_sink_checked = true
    local source = event:get_source ()
    local metadata_om = source:call ("get-object-manager", "metadata")
    local metadata = metadata_om and metadata_om:lookup {
      Constraint { "metadata.name", "=", "default" },
    }
    if metadata then
      local cur = metadata:find (0, "default.configured.audio.sink")
      if cur then
        local parsed = Json.Raw (cur):parse ()
        local cur_name = parsed and parsed ["name"]
        if cur_name == RDP_SINK_NAME or isPlatformSoundNode (cur_name) then
          log:info ("Remote RDP session startup: clearing stale default.configured.audio.sink ("
              .. tostring (cur_name) .. ")")
          metadata:set (0, "default.configured.audio.sink", nil, nil)
        end
      end
    end
  end,
}:register ()

-- 2b. Track external USB audio hotplugs and auto-select USB headsets as default
--     sink/source when plugged in (even if state-default-nodes stored an older
--     onboard or RDP sink), while honoring manual user overrides in Sound Settings.
SimpleEventHook {
  name = "default-nodes/qcom-fv-usb-hotplug-track",
  before = {
    "default-nodes/rescan-trigger",
  },
  interests = {
    EventInterest {
      Constraint { "event.type", "c", "session-item-added", "session-item-removed" },
      Constraint { "event.session-item.interface", "=", "linkable" },
      Constraint { "media.class", "#", "Audio/*" },
    },
  },
  execute = function (event)
    local props = event:get_properties ()
    local ev_type = props and props ["event.type"]
    local si = event:get_subject ()
    local node_name = (si and si.properties and si.properties ["node.name"]) or
        (props and props ["node.name"])
    if not node_name then
      return
    end

    if ev_type == "session-item-added" then
      if isUsbOutputNode (node_name) then
        active_usb_sinks [node_name] = true
        usb_sink_manual_override = false
        log:info ("External USB audio sink attached (" .. node_name .. "); arming auto-switch")
      elseif isUsbInputNode (node_name) then
        active_usb_sources [node_name] = true
        usb_source_manual_override = false
        log:info ("External USB audio source attached (" .. node_name .. "); arming auto-switch")
      end
    elseif ev_type == "session-item-removed" then
      if isUsbOutputNode (node_name) then
        active_usb_sinks [node_name] = nil
        if not hasAnyEntry (active_usb_sinks) then
          usb_sink_manual_override = false
        end
      elseif isUsbInputNode (node_name) then
        active_usb_sources [node_name] = nil
        if not hasAnyEntry (active_usb_sources) then
          usb_source_manual_override = false
        end
      end
    end
  end,
}:register ()

SimpleEventHook {
  name = "default-nodes/qcom-fv-prefer-external-usb",
  after = {
    "default-nodes/find-selected-default-node",
    "default-nodes/find-stored-default-node",
    "default-nodes/find-best-default-node",
  },
  before = {
    "default-nodes/apply-default-node",
  },
  interests = {
    EventInterest {
      Constraint { "event.type", "=", "select-default-node" },
      Constraint { "default-node.type", "c", "audio.sink", "audio.source" },
    },
  },
  execute = function (event)
    local props = event:get_properties ()
    local def_node_type = props and props ["default-node.type"]
    local is_sink = (def_node_type == "audio.sink")
    if is_sink and usb_sink_manual_override then
      return
    end
    if (not is_sink) and usb_source_manual_override then
      return
    end

    local selected_node = event:get_data ("selected-node")
    if selected_node and (
        selected_node:find ("^bluez_output%.") ~= nil or
        selected_node:find ("^bluez_input%.") ~= nil) then
      return
    end

    local available_nodes = event:get_data ("available-nodes")
    available_nodes = available_nodes and available_nodes:parse ()
    if not available_nodes then
      return
    end

    local best_usb_node = nil
    local best_usb_prio = -1
    for _, node_props in ipairs (available_nodes) do
      local name = node_props ["node.name"]
      local match = is_sink and isUsbOutputNode (name) or isUsbInputNode (name)
      if match then
        if is_sink then
          active_usb_sinks [name] = true
        else
          active_usb_sources [name] = true
        end
        local prio = nutils.get_session_priority (node_props)
        if prio > best_usb_prio then
          best_usb_prio = prio
          best_usb_node = name
        end
      end
    end

    if not best_usb_node then
      return
    end

    local source = event:get_source ()
    local metadata_om = source:call ("get-object-manager", "metadata")
    local metadata = metadata_om and metadata_om:lookup {
      Constraint { "metadata.name", "=", "default" },
    }
    if metadata then
      local key = "default.configured." .. def_node_type
      local cur = metadata:find (0, key)
      if cur then
        local parsed = Json.Raw (cur):parse ()
        local cur_name = parsed and parsed ["name"]
        if cur_name and cur_name ~= best_usb_node then
          metadata:set (0, key, nil, nil)
        end
      end
    end

    if selected_node ~= best_usb_node then
      log:info ("Auto-selecting external USB " .. def_node_type .. ": " .. best_usb_node)
      event:set_data ("selected-node", best_usb_node)
      event:set_data ("selected-node-priority", 30000 + best_usb_prio)
    end
  end,
}:register ()

-- 3. Track manual user Output/Input selections while a USB headset is connected,
--    and when switching Output Device back to RDP Remote Audio in a remote RDP
--    session, power down the onboard SoC card ("off" profile).
SimpleEventHook {
  name = "default-nodes/qcom-fv-return-to-rdp-sink",
  interests = {
    EventInterest {
      Constraint { "event.type", "=", "metadata-changed" },
      Constraint { "metadata.name", "=", "default" },
      Constraint { "event.subject.key", "c",
          "default.configured.audio.sink",
          "default.configured.audio.source" },
    },
  },
  execute = function (event)
    local props = event:get_properties ()
    local key = props and props ["event.subject.key"]
    local raw_val = props and props ["event.subject.value"]
    if not raw_val then
      return
    end

    local parsed = Json.Raw (raw_val):parse ()
    local chosen = parsed and parsed ["name"]
    if not chosen then
      return
    end

    if key == "default.configured.audio.sink" then
      if isUsbOutputNode (chosen) then
        usb_sink_manual_override = false
      elseif hasAnyEntry (active_usb_sinks) then
        usb_sink_manual_override = true
      end
      if is_headless and chosen == RDP_SINK_NAME then
        setPlatformSoundProfileOff (event:get_source ())
      end
    elseif key == "default.configured.audio.source" then
      if isUsbInputNode (chosen) then
        usb_source_manual_override = false
      elseif hasAnyEntry (active_usb_sources) then
        usb_source_manual_override = true
      end
    end
  end,
}:register ()

-- 4. Scope gnome-remote-desktop-daemon's GRD::RDP::AUDIO_PLAYBACK capture
--    streams strictly to qcom_fv_rdp_sink so GRD never holds hardware ALSA /
--    Bluetooth sinks open in RUNNING state or double-streams local audio.
SimpleEventHook {
  name = "linking/qcom-fv-scope-grd-audio",
  before = {
    "linking/find-defined-target",
    "linking/find-filter-target",
    "linking/find-media-role-target",
    "linking/find-default-target",
    "linking/find-best-target",
  },
  interests = {
    EventInterest {
      Constraint { "event.type", "=", "select-target" },
    },
  },
  execute = function (event)
    local source, om, si, si_props, si_flags, _ =
        lutils:unwrap_select_target_event (event)
    if not si_props or si_props ["media.name"] ~= "GRD::RDP::AUDIO_PLAYBACK" then
      return
    end

    local target_val = si_props ["target.object"] or si_props ["node.target"]
    local requested = nil
    if target_val ~= nil then
      local tv = tostring (target_val)
      for lnkbl in om:iterate { type = "SiLinkable" } do
        local lp = lnkbl.properties
        if lp and (tostring (lp ["node.id"]) == tv or
                   tostring (lp ["object.serial"]) == tv or
                   tostring (lp ["node.name"]) == tv) then
          requested = lnkbl
          break
        end
      end
    end

    if requested and requested.properties and
        requested.properties ["node.name"] == RDP_SINK_NAME then
      return
    end

    si_flags.was_handled = true
    event:set_data ("target", nil)
    event:stop_processing ()
  end,
}:register ()
