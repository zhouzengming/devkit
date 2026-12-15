// SPDX-License-Identifier: GPL-2.0-only
/*
 * DevKit Touch On-Screen Keyboard helper:
 * 1. Automatically opens GNOME Shell's On-Screen Keyboard for Wayland text-input-v3
 *    clients (such as Google Chrome / Chromium / Electron) that send only a single
 *    zwp_text_input_v3.enable() on initial focus instead of Mutter's double-enable
 *    panel-show request.
 * 2. Fixes GNOME Shell Keyboard._relayout() fixed-height latch bug where unmapped
 *    startup minHeight locks Clutter's height-set flag and clips the bottom key row
 *    below the screen edge on low-height panels (such as 800x480 DSI).
 * 3. Applies a compact layout (collapsing empty .word-suggestions bar, compact key
 *    padding, and comfortable horizontal aspect scaling) strictly on displays with
 *    physical or logical height <= 540 px (including 800x480 DSI running at 75% / 80%
 *    fractional desktop scaling), leaving 720p/1080p/4K external monitors untouched.
 */

import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';

import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';

const A11Y_APPLICATIONS_SCHEMA = 'org.gnome.desktop.a11y.applications';
const SHOW_KEYBOARD_KEY = 'screen-keyboard-enabled';
const TAP_MAX_DIST_PX = 22;
const TAP_MAX_DURATION_MS = 550;
const TAP_SETTLE_MS = 75;

const COMPACT_MAX_HEIGHT_PX = 540;
const COMPACT_STYLE_CLASS = 'devkit-osk-compact';
const COMPACT_SUB100_STYLE_CLASS = 'devkit-osk-sub100';
const COMPACT_FULL_KB_MIN_RAW_RATIO = 2.4;
const COMPACT_SIDE_MARGIN_PX = 84;
const COMPACT_KEYPAD_SCALE = 1.25;
const COMPACT_AUTH_PROMPT_SHIFT_Y = -96;
const KEY_SAME_DEBOUNCE_MS = 90;

export default class DevKitTouchOskExtension extends Extension {
    enable() {
        this._a11ySettings = new Gio.Settings({schema_id: A11Y_APPLICATIONS_SCHEMA});
        this._a11yChangedId = this._a11ySettings.connect('changed', () => {
            this._ensureKeyboardPatched();
        });
        this._seatTouchModeId = 0;
        this._lastDeviceIsTouch = Main.keyboard?._lastDeviceIsTouchscreen?.() ?? false;
        this._lastShownFocus = null;
        this._focusIdleId = 0;
        this._tapTimerId = 0;
        this._allocSyncIdleId = 0;
        this._pressInfo = null;
        this._patchedKb = null;

        this._backendDeviceChangedId = global.backend.connect(
            'last-device-changed',
            (_backend, device) => {
                const dtype = device.get_device_type();
                if (dtype === Clutter.InputDeviceType.KEYBOARD_DEVICE)
                    return;
                this._lastDeviceIsTouch =
                    dtype === Clutter.InputDeviceType.TOUCHSCREEN_DEVICE;
            }
        );

        this._stageCaptureId = global.stage.connect(
            'captured-event',
            (_stage, event) => this._onCapturedEvent(event)
        );

        const im = Main.inputMethod;
        if (im) {
            this._origUpdate = im.update;
            this._origFullReset = im._fullReset;

            const ext = this;
            im.update = function (...args) {
                const res = ext._origUpdate.apply(this, args);
                ext._onInputMethodUpdated();
                return res;
            };
            im._fullReset = function (...args) {
                ext._lastShownFocus = null;
                return ext._origFullReset.apply(this, args);
            };
        }

        const km = Main.keyboard;
        if (km) {
            const ext = this;
            this._origSyncEnabled = km._syncEnabled;
            km._syncEnabled = function (...args) {
                const res = ext._origSyncEnabled.apply(this, args);
                ext._ensureKeyboardPatched();
                return res;
            };

            // KeyboardManager connects a11ySettings::changed and seat::notify::touch-mode
            // via pre-bound `this._syncEnabled.bind(this)` in its constructor, which bypasses
            // `km._syncEnabled` on the first touch in GDM (where screen-keyboard-enabled=false).
            // Subscribe after KeyboardManager and wrap km.open so lazy Keyboard instances are
            // always patched before opening.
            if (km._seat?.connect) {
                this._seatTouchModeId = km._seat.connect('notify::touch-mode', () => {
                    this._ensureKeyboardPatched();
                });
            }

            if (typeof km.open === 'function') {
                this._origKmOpen = km.open;
                km.open = function (...args) {
                    ext._ensureKeyboardPatched();
                    return ext._origKmOpen.apply(this, args);
                };
            }

            if (typeof km.maybeHandleEvent === 'function') {
                this._origKmMaybeHandleEvent = km.maybeHandleEvent;
                km.maybeHandleEvent = function (event, ...rest) {
                    if (!event || !global.stage.get_event_actor(event))
                        return false;
                    return ext._origKmMaybeHandleEvent.call(this, event, ...rest);
                };
            }

            this._ensureKeyboardPatched();
        }
    }

    disable() {
        if (this._focusIdleId) {
            GLib.source_remove(this._focusIdleId);
            this._focusIdleId = 0;
        }
        if (this._tapTimerId) {
            GLib.source_remove(this._tapTimerId);
            this._tapTimerId = 0;
        }
        if (this._allocSyncIdleId) {
            GLib.source_remove(this._allocSyncIdleId);
            this._allocSyncIdleId = 0;
        }
        if (this._a11yChangedId && this._a11ySettings) {
            this._a11ySettings.disconnect(this._a11yChangedId);
            this._a11yChangedId = 0;
        }
        if (this._backendDeviceChangedId) {
            global.backend.disconnect(this._backendDeviceChangedId);
            this._backendDeviceChangedId = 0;
        }
        if (this._stageCaptureId) {
            global.stage.disconnect(this._stageCaptureId);
            this._stageCaptureId = 0;
        }

        const km = Main.keyboard;
        if (km) {
            if (this._seatTouchModeId && km._seat?.disconnect) {
                km._seat.disconnect(this._seatTouchModeId);
                this._seatTouchModeId = 0;
            }
            if (this._origKmOpen) {
                km.open = this._origKmOpen;
                this._origKmOpen = null;
            }
            if (this._origKmMaybeHandleEvent) {
                km.maybeHandleEvent = this._origKmMaybeHandleEvent;
                this._origKmMaybeHandleEvent = null;
            }
            if (this._origSyncEnabled) {
                km._syncEnabled = this._origSyncEnabled;
                this._origSyncEnabled = null;
            }
        }
        this._unpatchKeyboard();

        const im = Main.inputMethod;
        if (im) {
            if (this._origUpdate) {
                im.update = this._origUpdate;
                this._origUpdate = null;
            }
            if (this._origFullReset) {
                im._fullReset = this._origFullReset;
                this._origFullReset = null;
            }
        }

        this._pressInfo = null;
        this._lastShownFocus = null;
        this._a11ySettings = null;
    }

    _ensureKeyboardPatched() {
        const kb = Main.keyboard?._keyboard ?? null;
        if (kb === this._patchedKb)
            return;

        if (this._patchedKb)
            this._unpatchKeyboard();

        if (!kb)
            return;

        this._patchKeyboard(kb);
    }

    _hasVisibleSuggestions(suggestions) {
        if (!suggestions)
            return false;
        for (const child of suggestions) {
            if (child.visible)
                return true;
        }
        return false;
    }

    _syncSuggestionsVisibility(kb, isCompact) {
        const suggestions = kb._suggestions;
        if (!suggestions)
            return;
        if (!isCompact) {
            suggestions.show();
            return;
        }
        if (this._hasVisibleSuggestions(suggestions))
            suggestions.show();
        else
            suggestions.hide();
    }

    _getMonitorScale(monitor) {
        if (monitor && typeof monitor.index === 'number' &&
            typeof global.display?.get_monitor_scale === 'function') {
            const sc = global.display.get_monitor_scale(monitor.index);
            if (Number.isFinite(sc) && sc > 0)
                return sc;
        }
        return 1;
    }

    _isCompactMonitor(monitor) {
        if (!monitor)
            return false;
        if (monitor.height <= COMPACT_MAX_HEIGHT_PX)
            return true;
        const scale = this._getMonitorScale(monitor);
        return Math.round(monitor.height * scale) <= COMPACT_MAX_HEIGHT_PX;
    }

    _applyAspectRatio(kb, monitor, isCompact, availGridHeight) {
        const ac = kb._aspectContainer;
        if (!ac)
            return;
        const rawRatio = ac._devkitRawRatio ?? ac._ratio ?? 1;
        if (!isCompact || !monitor || monitor.width <= monitor.height) {
            ac._ratio = rawRatio;
        } else {
            const gridH = Math.max(120, availGridHeight);
            const scale = Math.min(1, this._getMonitorScale(monitor));
            const sideMargin = Math.round(COMPACT_SIDE_MARGIN_PX / scale);
            const targetWidth = Math.max(320, monitor.width - sideMargin);
            if (rawRatio >= COMPACT_FULL_KB_MIN_RAW_RATIO) {
                // Keep full keyboard physical width (~716 physical px on 800x480) stable across 75%/80%/100% scales.
                ac._ratio = targetWidth / gridH;
            } else {
                // Keep numeric / phone keypads naturally narrow.
                ac._ratio = Math.min(rawRatio * COMPACT_KEYPAD_SCALE, targetWidth / gridH);
            }
        }
        ac.queue_relayout();
    }

    _useDesktopExtendedPurpose(purpose) {
        return purpose !== Clutter.InputContentPurpose.DIGITS &&
            purpose !== Clutter.InputContentPurpose.NUMBER &&
            purpose !== Clutter.InputContentPurpose.PHONE;
    }

    _wireLayerKeys(kb) {
        if (!kb._layers)
            return;

        for (const [levelName, layer] of Object.entries(kb._layers)) {
            if (!layer?.get_children)
                continue;
            for (const child of layer.get_children()) {
                if (!child)
                    continue;

                if (levelName === 'default' &&
                    child._icon?.icon_name === 'osk-caps-lock-symbolic' &&
                    !child._devkitCapsWired) {
                    child._devkitCapsWired = true;
                    child.connect('released', () => {
                        if (kb._currentPage === kb._layers?.['shift'])
                            kb._setLatched?.(true);
                    });
                }

                if (!child._devkitDebounceWired &&
                    typeof child._press === 'function' &&
                    typeof child._release === 'function') {
                    child._devkitDebounceWired = true;
                    child._devkitLastReleaseMs = 0;
                    const origPress = child._press;
                    const origRelease = child._release;

                    child._press = function (button, ...rest) {
                        const nowMs = GLib.get_monotonic_time() / 1000;
                        if (button === this.keyButton &&
                            (nowMs - this._devkitLastReleaseMs) < KEY_SAME_DEBOUNCE_MS) {
                            this._pressed = false;
                            return;
                        }
                        return origPress.call(this, button, ...rest);
                    };

                    child._release = function (button, commitString, ...rest) {
                        const deleteRepeating = !!kb._keyboardController?._deleteEnabled;
                        if (!this._pressed && !deleteRepeating) {
                            if (this._pressTimeoutId !== 0) {
                                GLib.source_remove(this._pressTimeoutId);
                                this._pressTimeoutId = 0;
                            }
                            return;
                        }

                        const nowMs = GLib.get_monotonic_time() / 1000;
                        if (button === this.keyButton && !deleteRepeating &&
                            (nowMs - this._devkitLastReleaseMs) < KEY_SAME_DEBOUNCE_MS) {
                            if (this._pressTimeoutId !== 0) {
                                GLib.source_remove(this._pressTimeoutId);
                                this._pressTimeoutId = 0;
                            }
                            this._pressed = false;
                            return;
                        }

                        if (button === this.keyButton)
                            this._devkitLastReleaseMs = nowMs;
                        return origRelease.call(this, button, commitString, ...rest);
                    };
                }
            }
        }
    }

    _syncAuthPromptShift(kb, forceReset = false) {
        const dialog = Main.screenShield?._dialog;
        const promptActor = dialog?._authPrompt ?? dialog?._promptBox ?? null;
        if (!promptActor)
            return;

        try {
            if (typeof promptActor.get_stage === 'function' && !promptActor.get_stage())
                return;

            const monitor = Main.layoutManager.keyboardMonitor ??
                Main.layoutManager.primaryMonitor;
            const isCompact = this._isCompactMonitor(monitor);
            const shouldShift = !forceReset && !!kb?.visible && isCompact;
            const targetY = shouldShift ? COMPACT_AUTH_PROMPT_SHIFT_Y : 0;

            if (promptActor.translation_y === targetY &&
                !promptActor.get_transition?.('translation-y'))
                return;

            if (typeof promptActor.ease === 'function') {
                promptActor.ease({
                    translation_y: targetY,
                    duration: 140,
                    mode: Clutter.AnimationMode.EASE_OUT_QUAD,
                });
            } else {
                promptActor.translation_y = targetY;
            }
        } catch {
            // Ignore already-disposed AuthPrompt during GNOME Shell teardown.
        }
    }

    _patchKeyboard(kb) {
        this._patchedKb = kb;
        const ext = this;

        kb._devkitOrigRelayout = kb._relayout;
        kb._devkitOrigUpdateLayout = kb._updateLayout;
        kb._devkitOrigAddSuggestion = kb.addSuggestion;
        kb._devkitOrigResetSuggestions = kb.resetSuggestions;
        kb._devkitOrigSetSuggestionsVisible = kb.setSuggestionsVisible;

        kb._updateLayout = function (groupName, purpose) {
            const effectivePurpose = ext._useDesktopExtendedPurpose(purpose)
                ? Clutter.InputContentPurpose.TERMINAL
                : purpose;
            const res = kb._devkitOrigUpdateLayout.call(this, groupName, effectivePurpose);
            ext._wireLayerKeys(this);
            return res;
        };

        kb._devkitVisChangedId = kb.connect('visibility-changed', () => {
            ext._syncAuthPromptShift(kb, false);
        });

        const ac = kb._aspectContainer;
        if (ac) {
            ac._devkitRawRatio = ac._ratio || 1;
            ac._devkitOrigSetRatio = ac.setRatio;
            ac.setRatio = function (relWidth, relHeight) {
                this._devkitRawRatio = (relHeight > 0) ? (relWidth / relHeight) : 1;
                const monitor = Main.layoutManager.keyboardMonitor ??
                    Main.layoutManager.primaryMonitor;
                const isCompact = ext._isCompactMonitor(monitor);
                const suggH = (kb._suggestions?.visible ? kb._suggestions.height : 0) || 0;
                const estGridH = Math.max(120, (kb.height || 168) - suggH);
                ext._applyAspectRatio(kb, monitor, isCompact, estGridH);
            };

            kb._devkitAllocNotifyId = ac.connect('notify::allocation', () => {
                if (!kb._keyboardVisible && !kb._keyboardRequested)
                    return;
                const box = ac.get_allocation_box();
                const neededH = Math.ceil(box.y2);
                if (neededH <= 0 || kb.height <= 0 || neededH <= kb.height)
                    return;

                if (ext._allocSyncIdleId)
                    return;
                ext._allocSyncIdleId = GLib.idle_add(GLib.PRIORITY_DEFAULT_IDLE, () => {
                    ext._allocSyncIdleId = 0;
                    if (ext._patchedKb !== kb)
                        return GLib.SOURCE_REMOVE;
                    const curBox = ac.get_allocation_box();
                    const curNeeded = Math.ceil(curBox.y2);
                    if (curNeeded > kb.height) {
                        kb.height = curNeeded;
                        if (kb._keyboardVisible && !kb._gestureInProgress) {
                            kb.remove_transition('translation-y');
                            kb.translation_y = -curNeeded;
                        }
                    }
                    return GLib.SOURCE_REMOVE;
                });
            });
        }

        kb._devkitDestroyId = kb.connect('destroy', () => {
            if (ext._patchedKb === kb) {
                kb._devkitAllocNotifyId = 0;
                kb._devkitVisChangedId = 0;
                kb._devkitDestroyId = 0;
                ext._syncAuthPromptShift(kb, true);
                ext._patchedKb = null;
            }
        });

        kb._relayout = function () {
            const monitor = Main.layoutManager.keyboardMonitor;
            if (!monitor)
                return;

            const isCompact = ext._isCompactMonitor(monitor);
            const isSub100 = isCompact && ext._getMonitorScale(monitor) < 0.95;
            if (isCompact)
                this.add_style_class_name(COMPACT_STYLE_CLASS);
            else
                this.remove_style_class_name(COMPACT_STYLE_CLASS);

            if (isSub100)
                this.add_style_class_name(COMPACT_SUB100_STYLE_CLASS);
            else
                this.remove_style_class_name(COMPACT_SUB100_STYLE_CLASS);

            ext._syncSuggestionsVisibility(this, isCompact);

            const keyboardBox = Main.layoutManager.keyboardBox;
            if ((this._keyboardRequested || this._keyboardVisible) &&
                keyboardBox && !keyboardBox.visible)
                keyboardBox.show();

            // Clear Clutter's fixed-height latch so get_preferred_height queries children.
            this.set_width(monitor.width);
            this.set_height(-1);
            this.ensure_style();
            this._suggestions?.ensure_style?.();
            this._aspectContainer?.ensure_style?.();

            const [minHeight] = this.get_preferred_height(monitor.width);
            const minH = Math.ceil(minHeight);
            const targetH = (monitor.width > monitor.height)
                ? Math.floor(monitor.height / 3)
                : Math.floor(monitor.height / 4);
            const maxH = Math.max(minH, Math.floor(monitor.height / 2));
            const finalH = Math.clamp(targetH, minH, maxH);

            const suggH = this._suggestions?.visible
                ? Math.ceil(this._suggestions.get_preferred_height(monitor.width)[0])
                : 0;
            ext._applyAspectRatio(this, monitor, isCompact, Math.max(120, finalH - suggH));

            this.height = finalH;

            if (this._keyboardVisible && !this._gestureInProgress &&
                !this.get_transition('translation-y'))
                this.translation_y = -finalH;

            ext._syncAuthPromptShift(this, false);
        };

        kb.addSuggestion = function (...args) {
            const res = kb._devkitOrigAddSuggestion.apply(this, args);
            if (this._keyboardVisible || this._keyboardRequested)
                this._relayout();
            return res;
        };

        kb.resetSuggestions = function (...args) {
            const res = kb._devkitOrigResetSuggestions.apply(this, args);
            const monitor = Main.layoutManager.keyboardMonitor;
            const isCompact = ext._isCompactMonitor(monitor);
            ext._syncSuggestionsVisibility(this, isCompact);
            if (this._keyboardVisible || this._keyboardRequested)
                this._relayout();
            return res;
        };

        kb.setSuggestionsVisible = function (...args) {
            const res = kb._devkitOrigSetSuggestionsVisible.apply(this, args);
            const monitor = Main.layoutManager.keyboardMonitor;
            const isCompact = ext._isCompactMonitor(monitor);
            ext._syncSuggestionsVisibility(this, isCompact);
            if (this._keyboardVisible || this._keyboardRequested)
                this._relayout();
            return res;
        };

        // Rebuild current key layers immediately so *-extended desktop layout & debounce take effect now.
        kb._updateKeys?.();
        kb._relayout();
        this._syncAuthPromptShift(kb, false);
    }

    _unpatchKeyboard() {
        const kb = this._patchedKb;
        if (!kb)
            return;
        this._patchedKb = null;

        if (this._allocSyncIdleId) {
            GLib.source_remove(this._allocSyncIdleId);
            this._allocSyncIdleId = 0;
        }

        const ac = kb._aspectContainer;
        if (ac) {
            if (kb._devkitAllocNotifyId) {
                ac.disconnect(kb._devkitAllocNotifyId);
                kb._devkitAllocNotifyId = 0;
            }
            if (ac._devkitOrigSetRatio) {
                ac.setRatio = ac._devkitOrigSetRatio;
                delete ac._devkitOrigSetRatio;
            }
            if (ac._devkitRawRatio !== undefined) {
                ac._ratio = ac._devkitRawRatio;
                delete ac._devkitRawRatio;
                ac.queue_relayout();
            }
        }

        if (kb._devkitVisChangedId) {
            kb.disconnect(kb._devkitVisChangedId);
            kb._devkitVisChangedId = 0;
        }
        if (kb._devkitDestroyId) {
            kb.disconnect(kb._devkitDestroyId);
            kb._devkitDestroyId = 0;
        }

        if (kb._devkitOrigRelayout) {
            kb._relayout = kb._devkitOrigRelayout;
            delete kb._devkitOrigRelayout;
        }
        if (kb._devkitOrigUpdateLayout) {
            kb._updateLayout = kb._devkitOrigUpdateLayout;
            delete kb._devkitOrigUpdateLayout;
        }
        if (kb._devkitOrigAddSuggestion) {
            kb.addSuggestion = kb._devkitOrigAddSuggestion;
            delete kb._devkitOrigAddSuggestion;
        }
        if (kb._devkitOrigResetSuggestions) {
            kb.resetSuggestions = kb._devkitOrigResetSuggestions;
            delete kb._devkitOrigResetSuggestions;
        }
        if (kb._devkitOrigSetSuggestionsVisible) {
            kb.setSuggestionsVisible = kb._devkitOrigSetSuggestionsVisible;
            delete kb._devkitOrigSetSuggestionsVisible;
        }

        this._syncAuthPromptShift(kb, true);
        kb.remove_style_class_name(COMPACT_STYLE_CLASS);
        kb.remove_style_class_name(COMPACT_SUB100_STYLE_CLASS);
        kb._suggestions?.show?.();
        kb._updateKeys?.();
        kb._relayout?.();
    }

    _shouldAutoShow(isTouchEvent = false) {
        const a11yEnabled =
            this._a11ySettings?.get_boolean(SHOW_KEYBOARD_KEY) ?? false;
        if (a11yEnabled)
            return true;
        if (isTouchEvent || this._lastDeviceIsTouch)
            return true;
        return Main.keyboard?._lastDeviceIsTouchscreen?.() ?? false;
    }

    _isInShellKeyboardOrPanel(event) {
        const actor = global.stage.get_event_actor(event);
        if (!actor)
            return false;
        if (Main.layoutManager.keyboardBox?.contains(actor))
            return true;
        if (actor._extendedKeys || actor.extendedKey)
            return true;
        const langActor = Main.keyboard?._keyboard?._languagePopup?.actor;
        if (langActor?.contains(actor))
            return true;
        if (Main.layoutManager.panelBox?.contains(actor))
            return true;
        return false;
    }

    _requestShowOsk() {
        const im = Main.inputMethod;
        if (!im || !im.currentFocus)
            return;

        Main.keyboard?._syncEnabled?.();
        this._ensureKeyboardPatched();
        if (Main.keyboard?.visible)
            return;

        im.set_input_panel_state(Clutter.InputPanelState.ON);
        if (Main.keyboard && !Main.keyboard._keyboard?._keyboardRequested)
            Main.keyboard.open(Main.layoutManager.focusIndex);
    }

    _onInputMethodUpdated() {
        const focus = Main.inputMethod?.currentFocus ?? null;
        if (!focus) {
            this._lastShownFocus = null;
            return;
        }
        if (focus === this._lastShownFocus)
            return;

        this._lastShownFocus = focus;
        if (!this._shouldAutoShow(false))
            return;

        if (this._focusIdleId)
            GLib.source_remove(this._focusIdleId);
        this._focusIdleId = GLib.idle_add(GLib.PRIORITY_DEFAULT_IDLE, () => {
            this._focusIdleId = 0;
            if (Main.inputMethod?.currentFocus && this._shouldAutoShow(false))
                this._requestShowOsk();
            return GLib.SOURCE_REMOVE;
        });
    }

    _onCapturedEvent(event) {
        const etype = event.type();
        const isTouchBegin = etype === Clutter.EventType.TOUCH_BEGIN;
        const isTouchEnd = etype === Clutter.EventType.TOUCH_END;
        const isBtnPress = etype === Clutter.EventType.BUTTON_PRESS;
        const isBtnRelease = etype === Clutter.EventType.BUTTON_RELEASE;

        if (!isTouchBegin && !isTouchEnd && !isBtnPress && !isBtnRelease)
            return Clutter.EVENT_PROPAGATE;

        if (isTouchBegin)
            this._lastDeviceIsTouch = true;

        if (isTouchBegin || isBtnPress) {
            if (this._isInShellKeyboardOrPanel(event)) {
                this._pressInfo = null;
                return Clutter.EVENT_PROPAGATE;
            }
            const [x, y] = event.get_coords();
            this._pressInfo = {
                x,
                y,
                isTouch: isTouchBegin,
                timeMs: GLib.get_monotonic_time() / 1000,
            };
            return Clutter.EVENT_PROPAGATE;
        }

        if ((isTouchEnd || isBtnRelease) && this._pressInfo) {
            const info = this._pressInfo;
            this._pressInfo = null;

            if (this._isInShellKeyboardOrPanel(event))
                return Clutter.EVENT_PROPAGATE;

            const [x, y] = event.get_coords();
            const dist = Math.hypot(x - info.x, y - info.y);
            const durMs = (GLib.get_monotonic_time() / 1000) - info.timeMs;
            if (dist > TAP_MAX_DIST_PX || durMs > TAP_MAX_DURATION_MS)
                return Clutter.EVENT_PROPAGATE;

            if (!this._shouldAutoShow(info.isTouch))
                return Clutter.EVENT_PROPAGATE;

            if (this._tapTimerId)
                GLib.source_remove(this._tapTimerId);
            this._tapTimerId = GLib.timeout_add(
                GLib.PRIORITY_DEFAULT,
                TAP_SETTLE_MS,
                () => {
                    this._tapTimerId = 0;
                    if (Main.inputMethod?.currentFocus &&
                        this._shouldAutoShow(info.isTouch))
                        this._requestShowOsk();
                    return GLib.SOURCE_REMOVE;
                }
            );
        }

        return Clutter.EVENT_PROPAGATE;
    }
}
