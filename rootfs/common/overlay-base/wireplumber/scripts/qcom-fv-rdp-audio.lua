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
local log = Log.open_topic ("s-qcom-fv-rdp-audio")

local RDP_SINK_NAME = "qcom_fv_rdp_sink"
local RDP_SINK_DESC = "RDP Remote Audio"

local is_headless = (args ["headless"] == true or args ["headless"] == "true")
local rdp_sink_node = nil
local grd_clients = {}
local initial_profile_handled = {}

local function isPlatformSoundCard (dev_name)
  return dev_name ~= nil and dev_name:find ("^alsa_card%.platform%-sound") ~= nil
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
    ["priority.driver"] = 2500,
    ["priority.session"] = 2500,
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

-- 2. Remote RDP / seatless startup: prefer RDP Remote Audio as initial
--    configured sink on the first select-default-node pass even if a prior
--    session persisted alsa_output.platform-sound.* in default-nodes.
local initial_default_sink_applied = false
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
    if not is_headless or initial_default_sink_applied then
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

    initial_default_sink_applied = true
    local source = event:get_source ()
    local metadata_om = source:call ("get-object-manager", "metadata")
    local metadata = metadata_om and metadata_om:lookup {
      Constraint { "metadata.name", "=", "default" },
    }
    if metadata then
      log:info ("Remote RDP session startup: setting default.configured.audio.sink to "
          .. RDP_SINK_NAME)
      metadata:set (0, "default.configured.audio.sink", "Spa:String:JSON",
          Json.Object { ["name"] = RDP_SINK_NAME }:to_string ())
    end
  end,
}:register ()

-- 3. When the user manually switches Output Device back to RDP Remote Audio in
--    a remote RDP session, power down the onboard SoC card ("off" profile).
SimpleEventHook {
  name = "default-nodes/qcom-fv-return-to-rdp-sink",
  interests = {
    EventInterest {
      Constraint { "event.type", "=", "metadata-changed" },
      Constraint { "metadata.name", "=", "default" },
      Constraint { "event.subject.key", "=", "default.configured.audio.sink" },
    },
  },
  execute = function (event)
    if not is_headless then
      return
    end

    local props = event:get_properties ()
    local raw_val = props and props ["event.subject.value"]
    if not raw_val then
      return
    end

    local parsed = Json.Raw (raw_val):parse ()
    if parsed and parsed ["name"] == RDP_SINK_NAME then
      setPlatformSoundProfileOff (event:get_source ())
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
