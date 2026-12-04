/*
 * Shadow OS web push: service worker registration, subscribe/unsubscribe, test push, and
 * platform guidance (Settings > System Notifications).
 *
 *   Desktop Chrome / Edge / Firefox / Safari 16+  work in a normal tab.
 *   Brave (desktop and Android)                   needs "Use Google services for push messaging".
 *   Android Chrome / Firefox / Samsung Internet   work in a tab or the installed app.
 *   iPhone / iPad (iOS 16.4+)                     only from the installed app (Add to Home Screen).
 */
(function () {
    'use strict';

    const ua = navigator.userAgent || '';
    const isIOS = /iPad|iPhone|iPod/.test(ua) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
    const isAndroid = /Android/i.test(ua);
    const isStandalone = () => window.matchMedia('(display-mode: standalone)').matches || navigator.standalone === true;
    const hasSW = 'serviceWorker' in navigator;
    const pushSupported = () => hasSW && 'PushManager' in window && 'Notification' in window;

    const csrf = () => (document.querySelector('meta[name="csrf-token"]') || {}).content || '';
    const toast = (msg, cat) => (window.SystemUI ? window.SystemUI.toast(msg, cat) : console.log(msg));

    async function isBrave() {
        try { return !!(navigator.brave && await navigator.brave.isBrave()); } catch (e) { return false; }
    }

    function urlB64ToUint8Array(base64String) {
        const padding = '='.repeat((4 - base64String.length % 4) % 4);
        const raw = window.atob((base64String + padding).replace(/-/g, '+').replace(/_/g, '/'));
        return Uint8Array.from(raw, c => c.charCodeAt(0));
    }

    function sameKey(subscription, key) {
        const current = subscription.options && subscription.options.applicationServerKey;
        if (!current) return true;  // browser doesn't expose it: assume it matches
        const a = new Uint8Array(current);
        return a.length === key.length && a.every((v, i) => v === key[i]);
    }

    function swReady(timeoutMs = 10000) {
        return Promise.race([
            navigator.serviceWorker.ready,
            new Promise((_, reject) => setTimeout(() => reject(new Error('The app service worker did not start. Reload the page and try again.')), timeoutMs)),
        ]);
    }

    async function serverKey() {
        const r = await fetch('/api/vapid_public_key');
        const data = await r.json().catch(() => ({}));
        if (!r.ok || !data.public_key) throw new Error(data.error || 'Push notifications are not configured on the server.');
        return urlB64ToUint8Array(data.public_key);
    }

    async function postJSON(url, body) {
        return fetch(url, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrf() },
            body: JSON.stringify(body || {}),
        });
    }

    async function currentSubscription() {
        if (!pushSupported()) return null;
        const reg = await swReady();
        return reg.pushManager.getSubscription();
    }

    async function subscribe() {
        const reg = await swReady();
        const key = await serverKey();
        let sub = await reg.pushManager.getSubscription();
        if (sub && !sameKey(sub, key)) {  // subscribed with an old server key: replace it
            await sub.unsubscribe();
            sub = null;
        }
        if (!sub) sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: key });
        const r = await postJSON('/api/notifications/subscribe', sub.toJSON());
        if (!r.ok) throw new Error(`The server could not save this device (${r.status}).`);
        return sub;
    }

    async function explain(err) {
        const msg = (err && err.message) || String(err);
        const name = err && err.name;
        if (name === 'AbortError' || /push service|registration failed/i.test(msg)) {
            if (await isBrave()) {
                return isAndroid
                    ? 'Brave blocks push by default. Open Brave Settings → Privacy and security, turn on "Use Google services for push messaging", restart Brave and try again.'
                    : 'Brave blocks push by default. Open brave://settings/privacy, turn on "Use Google services for push messaging", restart Brave and try again.';
            }
            return "Your browser's push service refused the request. Turn off VPNs, ad-blockers or privacy extensions for this site, update the browser, and try again.";
        }
        if (name === 'NotAllowedError') return 'Notifications are blocked for this site. Allow them in the browser\'s site settings, then try again.';
        return msg;
    }

    function blockedHelp() {
        if (isIOS) return 'Blocked. Open iPhone Settings → Notifications → Shadow OS and allow notifications.';
        if (isAndroid) return 'Blocked. Long-press the Shadow OS icon (or open site settings from the browser menu) → Notifications → Allow.';
        return 'Blocked. Click the icon left of the address bar → Site settings → Notifications → Allow, then reload.';
    }

    // ------------------------------------------------------------ settings UI

    function ui() {
        return {
            btn: document.getElementById('btnEnableNotifications'),
            test: document.getElementById('btnTestNotifications'),
            help: document.getElementById('notifyHelp'),
        };
    }

    function setState(text, handler, { color = '#00acc1', disabled = false, help = '', test = false } = {}) {
        const { btn, test: testBtn, help: helpEl } = ui();
        if (!btn) return;
        btn.textContent = text;
        btn.onclick = handler;
        btn.disabled = disabled;
        btn.style.borderColor = color;
        btn.style.color = color;
        btn.style.opacity = disabled ? 0.6 : 1;
        if (testBtn) testBtn.hidden = !test;
        if (helpEl) {
            helpEl.textContent = help;
            helpEl.hidden = !help;
        }
    }

    async function refresh() {
        if (!ui().btn) return;
        if (isIOS && !isStandalone()) {
            return setState('INSTALL APP FIRST', showInstallSteps, {
                color: '#ffb347',
                help: 'On iPhone and iPad, notifications only work from the installed app (iOS 16.4+): tap Share → Add to Home Screen, open Shadow OS from the new icon, then enable them here.',
            });
        }
        if (!pushSupported()) {
            return setState('UNSUPPORTED', null, {
                disabled: true, color: '#888',
                help: "This browser can't receive push notifications. Use Chrome, Edge, Firefox or Safari.",
            });
        }
        if (Notification.permission === 'denied') {
            return setState('BLOCKED BY BROWSER', null, { disabled: true, color: '#ff4444', help: blockedHelp() });
        }
        if (Notification.permission === 'granted') {
            try {
                if (await currentSubscription()) {
                    return setState('ENABLED · DISABLE', disable, {
                        color: 'cyan', test: true,
                        help: 'This device receives reminders, deadlines, rival and gate alerts. Enable it on each device you use.',
                    });
                }
            } catch (e) { /* fall through to enable */ }
            return setState('FINISH SETUP', enable, { help: 'Permission is granted but this device is not registered yet.' });
        }
        return setState('ENABLE', enable);
    }

    function showInstallSteps() {
        toast('Install first: tap the Share button, choose "Add to Home Screen", then open Shadow OS from the icon and enable notifications in Settings.', 'info');
    }

    async function enable() {
        if (isIOS && !isStandalone()) return showInstallSteps();
        if (!pushSupported()) return toast('This browser does not support push notifications.', 'warning');
        if (!window.isSecureContext) return toast('Push notifications need a secure HTTPS connection.', 'warning');

        // Ask straight from the click: iOS and Firefox ignore permission requests made later.
        let permission = Notification.permission;
        if (permission === 'default') permission = await Notification.requestPermission();
        if (permission !== 'granted') {
            toast(permission === 'denied' ? blockedHelp() : 'Notifications were not allowed.', 'warning');
            return refresh();
        }

        setState('ENABLING…', null, { disabled: true });
        try {
            await subscribe();
            toast('Notifications enabled on this device.', 'success');
        } catch (err) {
            console.warn('Push subscription failed:', err);
            const why = await explain(err);
            toast('Push subscription failed: ' + why, 'error');
            await refresh();
            const { help } = ui();
            if (help) { help.textContent = why; help.hidden = false; }
            return;
        }
        refresh();
    }

    async function disable() {
        try {
            const sub = await currentSubscription();
            if (sub) {
                await postJSON('/api/notifications/unsubscribe', { endpoint: sub.endpoint });
                await sub.unsubscribe();
            }
            toast('Push notifications disabled on this device.', 'success');
        } catch (e) {
            toast('Could not disable push notifications: ' + ((e && e.message) || e), 'error');
        }
        refresh();
    }

    async function sendTest() {
        const { test } = ui();
        if (test) test.disabled = true;
        try {
            const r = await postJSON('/api/notifications/test');
            const data = await r.json().catch(() => ({}));
            if (data.sent) {
                toast(`Test sent to ${data.sent} of ${data.devices} device${data.devices === 1 ? '' : 's'}. It should arrive within a few seconds.`, 'success');
            } else if (!data.devices) {
                toast('No device is registered yet. Enable notifications first.', 'warning');
            } else {
                toast('The push service rejected the test: ' + (data.errors || []).join(', '), 'error');
            }
        } catch (e) {
            toast('Could not send a test notification.', 'error');
        } finally {
            if (test) test.disabled = false;
        }
    }

    // ------------------------------------------------------------ boot

    window.requestNotificationPermission = enable;
    window.disableNotificationPermission = disable;
    window.updateNotificationButton = refresh;
    window.sendTestNotification = sendTest;

    document.addEventListener('DOMContentLoaded', function () {
        refresh();
        if (!hasSW) return;
        // The service worker also powers the offline page and install, so register it everywhere.
        navigator.serviceWorker.register('/service-worker.js').then(function () {
            // Keep an already-allowed device registered with the server (and on the current key).
            if (pushSupported() && Notification.permission === 'granted') {
                subscribe().catch(err => console.warn('Push re-registration failed:', err)).finally(refresh);
            }
        }).catch(err => console.error('Service Worker Error', err));
    });
})();
