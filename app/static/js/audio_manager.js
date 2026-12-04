/*
 * Sound effects.
 *
 * Volume goes through the Web Audio API (a GainNode). iPhone/iPad ignore `audio.volume` on
 * <audio> elements (it is read-only and always 1), so a plain-audio volume slider does nothing there.
 * Browsers without Web Audio fall back to <audio> elements.
 *
 * iOS starts audio only after a user gesture: the context is resumed on the first tap/click/key.
 * Sounds use the "ambient" audio session where supported, so they mix with music instead of
 * stopping it and follow the iPhone's silent switch.
 */
class AudioManager {
    constructor() {
        this.enabled = true;
        this.volume = 0.5;
        this.paths = {
            level_up: '/static/sounds/levelup.mp3',
            quest_complete: '/static/sounds/quest_complete.mp3',
            notification: '/static/sounds/popup.mp3',
            arise: '/static/sounds/arise.mp3',
            buy_item: '/static/sounds/buy_item.mp3',
            timer_alarm: '/static/sounds/timer_alarm.mp3',
            glitch_error: '/static/sounds/glitch_error.mp3',
        };
        this.buffers = {};   // Web Audio: decoded sounds
        this.elements = {};  // fallback: <audio> elements

        try {
            if (navigator.audioSession) navigator.audioSession.type = 'ambient';
        } catch (e) { /* not supported */ }

        const Ctx = window.AudioContext || window.webkitAudioContext;
        if (Ctx) {
            this.ctx = new Ctx();
            this.gain = this.ctx.createGain();
            this.gain.connect(this.ctx.destination);
            this._applyVolume();
            Object.entries(this.paths).forEach(([name, path]) => this._decode(name, path));
            const unlock = () => this._resume();
            ['pointerdown', 'touchend', 'keydown'].forEach(ev =>
                document.addEventListener(ev, unlock, { capture: true, passive: true }));
        } else {
            Object.entries(this.paths).forEach(([name, path]) => {
                const audio = new Audio(path);
                audio.preload = 'auto';
                this.elements[name] = audio;
            });
        }
    }

    // Human hearing is logarithmic: squaring makes the linear slider feel even
    _level() {
        return Math.pow(Math.max(0, Math.min(1, this.volume)), 2);
    }

    _applyVolume() {
        if (!this.gain) return;
        this.gain.gain.cancelScheduledValues(this.ctx.currentTime);
        this.gain.gain.value = this._level();  // takes effect immediately, even on a sound already playing
    }

    _resume() {
        if (this.ctx && this.ctx.state !== 'running') return this.ctx.resume().catch(() => {});
        return Promise.resolve();
    }

    // True if audio can play right now. Before the first tap, browsers keep resume() pending until
    // the user interacts: don't wait for it, or the sound would play late on some unrelated tap.
    _canPlayNow() {
        if (this.ctx.state === 'running') return Promise.resolve(true);
        const timeout = new Promise(resolve => setTimeout(() => resolve(false), 250));
        return Promise.race([this._resume().then(() => this.ctx.state === 'running'), timeout]);
    }

    _decode(name, path) {
        this.buffers[name] = fetch(path)
            .then(r => r.arrayBuffer())
            .then(data => new Promise((resolve, reject) => this.ctx.decodeAudioData(data, resolve, reject)))
            .catch(err => { console.log(`Audio load failed for ${name}:`, err); return null; });
    }

    play(name) {
        if (!this.enabled) return;
        if (this.ctx) {
            const pending = this.buffers[name];
            if (!pending) return console.warn(`Sound '${name}' not found.`);
            Promise.all([pending, this._canPlayNow()]).then(([buffer, canPlay]) => {
                if (!buffer || !canPlay) return;  // blocked until the first tap: skip, never play late
                const source = this.ctx.createBufferSource();
                source.buffer = buffer;
                source.connect(this.gain);
                source.start();
            }).catch(err => console.log(`Audio playback failed for ${name}:`, err));
            return;
        }
        const sound = this.elements[name];
        if (!sound) return console.warn(`Sound '${name}' not found.`);
        sound.currentTime = 0;
        sound.volume = this._level();
        const playing = sound.play();
        if (playing) playing.catch(err => console.log(`Audio playback failed for ${name}:`, err));
    }

    // Called from a tap (e.g. starting the focus timer) so later sounds may play without one.
    prime(name) {
        if (this.ctx) return this._resume();
        const sound = this.elements[name];
        if (!sound) return;
        sound.muted = true;  // `volume = 0` is ignored on iOS, `muted` is not
        sound.play().then(() => {
            sound.pause();
            sound.currentTime = 0;
            sound.muted = false;
        }).catch(() => { sound.muted = false; });
    }

    toggle() {
        this.enabled = !this.enabled;
        return this.enabled;
    }

    setVolume(vol) {
        this.volume = parseFloat(vol);
        if (isNaN(this.volume)) this.volume = 0.5;
        this._applyVolume();
    }
}

// Global Instance
window.audioManager = new AudioManager();
