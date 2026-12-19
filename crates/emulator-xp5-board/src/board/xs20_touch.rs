//! Experimental X-S20 LCD digitizer. Only the touch target is present on
//! this bus. Sample contacts at a read START, not on every byte. The GPIO
//! pulse is a modelling assumption, distinct from the I2C transfer IRQ.
use fujimod_emulator_devices::{
    Cx, Device,
    capability::TouchPanel,
    checkpoint::Checkpoint,
    graph::DeviceWindow,
    parts::{
        i2c::Bus,
        touch_input::{ContactInput, Phase},
    },
    xp5::pins::SharedPins,
};
use fujimod_emulator_ip::socionext::i2c::{Controller, Options};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::{cell::Cell, collections::VecDeque};

const TAG: &str = "xs20-touch-v1";
const PULSE: u64 = 5_000_000;

#[derive(Default, Serialize, Deserialize)]
struct Wire {
    live: Cell<Option<(u16, u16)>>,
    latched: [u8; 26],
    offset: usize,
    reads: u64,
    reports: u64,
    command: Vec<u8>,
    writes: u64,
}

fn packet(at: Option<(u16, u16)>) -> [u8; 26] {
    let mut bytes = [0; 26];
    bytes[0] = 26;
    if let Some((x, y)) = at {
        bytes[5] = 1;
        bytes[8] = 0x80;
        // The panel reports one-based positions. The driver reverses
        // both axes, then the UI rotates them back for the rear LCD.
        bytes[9..11].copy_from_slice(&(x + 1).to_le_bytes());
        bytes[11..13].copy_from_slice(&(y + 1).to_le_bytes());
    }
    bytes
}

impl Wire {
    fn valid(self) -> Result<Self, String> {
        if self.offset > 26
            || self.command.len() > 64
            || self.live.get().is_some_and(|(x, y)| x >= 960 || y >= 640)
        {
            return Err("invalid touch wire".into());
        }
        Ok(self)
    }
}
impl Bus for Wire {
    fn start(&mut self, address: u16, read: bool) -> bool {
        if address != 0x24 {
            return false;
        }
        self.offset = 0;
        if read {
            self.reads += 1;
            self.latched = packet(self.live.get());
        } else {
            self.writes += 1;
            self.command.clear();
        }
        true
    }
    fn write(&mut self, byte: u8) -> Result<(), String> {
        if self.command.len() >= 64 {
            return Err("touch command too long".into());
        }
        self.command.push(byte);
        Ok(())
    }
    fn read(&mut self) -> Result<u8, String> {
        let byte = *self
            .latched
            .get(self.offset)
            .ok_or("touch report overrun")?;
        self.offset += 1;
        if self.offset == 26 {
            self.reports += 1;
        }
        Ok(byte)
    }
    fn stop(&mut self) {}
    fn save(&self) -> Value {
        serde_json::json!(self)
    }
    fn restore(&mut self, value: &Value) -> Result<(), String> {
        *self = serde_json::from_value::<Self>(value.clone())
            .map_err(|e| e.to_string())?
            .valid()?;
        Ok(())
    }
    fn checkpoint(&self) -> Result<Checkpoint, String> {
        Checkpoint::encode(TAG, self)
    }
    fn validate_checkpoint(&self, s: &Checkpoint) -> Result<(), String> {
        s.decode::<Self>(TAG)?.valid().map(|_| ())
    }
    fn restore_checkpoint(&mut self, s: &Checkpoint) -> Result<(), String> {
        *self = s.decode::<Self>(TAG)?.valid()?;
        Ok(())
    }
}

#[derive(Default, Serialize, Deserialize)]
struct Events {
    pending: VecDeque<ContactInput>,
    low: Option<u64>,
    pulses: u64,
}

pub(super) struct Panel {
    controller: Controller<Wire>,
    pins: SharedPins,
    events: Events,
}
impl Panel {
    pub(super) fn new(w: &DeviceWindow, pins: SharedPins) -> Result<Self, String> {
        if w.base != 0xff926000
            || w.size != 4096
            || w.options.contains_key("targets")
            || w.options.get("interrupt").and_then(toml::Value::as_integer) != Some(290)
        {
            return Err("unexpected X-S20 LCD bus wiring".into());
        }
        // Unconnected XP5 pads default high. The panel drives this one
        // low between reports, including before the very first Down.
        pins.lock()
            .map_err(|_| "LCD pad unavailable")?
            .set_input(0, 2, false);
        let controller = Controller::new(
            Options {
                base: w.base,
                irq: 290,
                byte_ns: 90_000,
            },
            Wire::default(),
        )?;
        Ok(Self {
            controller,
            pins,
            events: Events::default(),
        })
    }
    fn decode_events(&self, state: &Checkpoint) -> Result<Events, String> {
        let events: Events = state.decode(self.name())?;
        if events.pending.len() > 4096
            || events
                .pending
                .iter()
                .any(|e| e.contact != 0 || e.x >= 960 || e.y >= 640)
        {
            return Err("invalid queued LCD contact".into());
        }
        Ok(events)
    }

    fn service(&mut self, now: u64) {
        if self.events.low.is_some_and(|t| t <= now) {
            self.pins.lock().unwrap().set_input(0, 2, false);
            self.events.low = None;
        }
        if self.events.pending.front().is_some_and(|e| e.tick <= now) {
            let e = self.events.pending.pop_front().unwrap();
            self.controller
                .bus()
                .live
                .set((e.phase != Phase::Up).then_some((e.x, e.y)));
            self.pins.lock().unwrap().set_input(0, 2, true);
            self.events.low = Some(now.saturating_add(PULSE));
            self.events.pulses += 1;
        }
    }
}
impl TouchPanel for Panel {
    fn touch_period(&self) -> Result<u64, String> {
        Ok(90_000_000)
    }
    fn admit_touch(&self, now: u64, script: &[ContactInput]) -> Result<(), String> {
        let mut active = self.controller.bus().live.get().is_some();
        let mut earliest = self.events.low.map_or(0, |t| t.saturating_add(1));
        for e in &self.events.pending {
            earliest = e.tick.saturating_add(PULSE + 1);
            active = e.phase != Phase::Up;
        }
        if script.len() + self.events.pending.len() > 4096 {
            return Err("touch queue full".into());
        }
        for e in script {
            if e.contact != 0
                || e.x >= 960
                || e.y >= 640
                || e.tick < now
                || e.tick < earliest
                || active == (e.phase == Phase::Down)
            {
                return Err("invalid touch position, timing or phase".into());
            }
            active = e.phase != Phase::Up;
            earliest = e.tick.saturating_add(PULSE + 1);
        }
        Ok(())
    }
    fn touch(&mut self, now: u64, script: &[ContactInput]) -> Result<(), String> {
        self.admit_touch(now, script)?;
        self.events.pending.extend(script.iter().copied());
        Ok(())
    }
}
impl Device for Panel {
    fn name(&self) -> &'static str {
        "xs20-touch-bus"
    }
    fn touch_panel(&self) -> Option<&(dyn TouchPanel + 'static)> {
        Some(self)
    }
    fn touch_panel_mut(&mut self) -> Option<&mut (dyn TouchPanel + 'static)> {
        Some(self)
    }
    fn read(&mut self, cx: &mut Cx<'_>, address: u64, size: u8) -> u64 {
        self.controller.read(cx, address, size)
    }
    fn write(&mut self, cx: &mut Cx<'_>, address: u64, size: u8, value: u64) {
        self.controller.write(cx, address, size, value);
    }
    fn pollable(&self, address: u64, size: u8) -> bool {
        self.controller.pollable(address, size)
    }
    fn advance(&mut self, cx: &mut Cx<'_>) {
        self.service(cx.now());
    }
    fn event(&mut self, cx: &mut Cx<'_>, token: u64) {
        self.service(cx.now());
        self.controller.event(cx, token);
    }
    fn next_deadline(&self, now: u64) -> Option<u64> {
        self.events
            .low
            .into_iter()
            .chain(self.events.pending.front().map(|e| e.tick))
            .min()
            .map(|t| t.max(now))
    }
    fn save(&self) -> Value {
        serde_json::json!({"events":self.events,"i2c":self.controller.save()})
    }
    fn restore(&mut self, v: &Value) -> Result<(), String> {
        let events = self.decode_events(&Checkpoint::encode(self.name(), &v["events"])?)?;
        self.controller.restore(&v["i2c"])?;
        self.events = events;
        Ok(())
    }
    fn checkpoint(&self) -> Result<Checkpoint, String> {
        Ok(Checkpoint::encode(self.name(), &self.events)?
            .with_children(vec![self.controller.checkpoint()?]))
    }
    fn validate_checkpoint(&self, s: &Checkpoint) -> Result<(), String> {
        self.decode_events(s)?;
        let [ctrl] = s.children() else {
            return Err("expected touch bus snapshot".into());
        };
        self.controller.validate_checkpoint(ctrl)
    }
    fn restore_checkpoint(&mut self, s: &Checkpoint) -> Result<(), String> {
        self.validate_checkpoint(s)?;
        self.controller.restore_checkpoint(&s.children()[0])?;
        self.events = self.decode_events(s)?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sample_at_start_and_restore_mid_packet() {
        let mut wire = Wire::default();
        assert!(!wire.start(0x55, true));
        wire.live.set(Some((600, 285)));
        assert!(wire.start(0x24, true));
        let first = wire.read().unwrap();
        let saved = wire.checkpoint().unwrap();
        let mut other = Wire::default();
        other.restore_checkpoint(&saved).unwrap();
        other.live.set(None);
        let mut bytes = [0; 26];
        bytes[0] = first;
        for byte in &mut bytes[1..] {
            *byte = other.read().unwrap();
        }
        assert_eq!(&bytes[5..13], &[1, 0, 0, 0x80, 89, 2, 30, 1]);
        assert!(other.read().is_err());
        assert_eq!(other.reports, 1);
        assert!(other.start(0x24, true));
        assert_eq!(other.latched[5], 0);
    }

    #[test]
    fn single_finger_limits() {
        assert_eq!(&packet(Some((0, 0)))[9..13], &[1, 0, 1, 0]);
        assert_eq!(&packet(Some((959, 639)))[9..13], &[192, 3, 128, 2]);
    }
}
