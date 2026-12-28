"""What to do, and when, while a camera is not delivering new pictures.

Pure logic: no threads, no network. The fault is kept in the state file so a
service restart (one of the repair steps) does not start the sequence again.
"""

RECONNECT_AFTER = 60          # then every RECONNECT_EVERY
RECONNECT_EVERY = 60
EMAIL_AFTER = 300             # or as soon as one picture is lost
REBOOT_AFTER = 600
URGENT_AFTER = 1800
REMIND_EVERY = 6 * 3600


class FaultTracker:
    def __init__(self, store):
        self.store = store

    @property
    def fault(self):
        return self.store.get("fault")

    def fail(self, now, reason):
        """A picture could not be taken, or the stream went quiet."""
        f = self.fault
        if f is None:
            f = {"since": now, "reason": reason, "lost": 0, "done": [], "notes": []}
        elif f["reason"] == reason:
            return
        self.store.update(fault={**f, "reason": reason})

    def lost_slot(self):
        f = self.fault
        if f:
            self.store.update(fault={**f, "lost": f["lost"] + 1})

    def note(self, text):
        f = self.fault
        if f:
            self.store.update(fault={**f, "notes": f["notes"] + [text]})

    def stream_ok(self):
        """The stream came back before any picture was lost: nothing to report."""
        f = self.fault
        if f and f["lost"] == 0 and "email" not in f["done"] and f["reason"] in ("stale", "offline"):
            self.store.update(fault=None)

    def recovered(self):
        """A new picture was saved. Returns the fault that ended, if any."""
        f = self.fault
        if f:
            self.store.update(fault=None)
        return f

    def due(self, now):
        """Repair steps due now, in order. Each is recorded before it is returned."""
        f = self.fault
        if not f:
            return []
        age, done, steps = now - f["since"], list(f["done"]), []
        f = dict(f)
        if age < 0:                      # the Pi's clock was corrected backwards
            f["since"], age = now, 0

        def once(name, when):
            if when and name not in done:
                done.append(name)
                steps.append(name)

        if age >= RECONNECT_AFTER and now - f.get("reconnected", 0) >= RECONNECT_EVERY:
            f["reconnected"] = now
            steps.append("reconnect")
        once("email", age >= EMAIL_AFTER or f["lost"] >= 1)
        once("reboot_camera", age >= REBOOT_AFTER)
        once("reboot_camera_again", age >= URGENT_AFTER)
        if "urgent" in done and now - f.get("reminded", now) >= REMIND_EVERY:
            f["reminded"] = now
            steps.append("reminder")
        if age >= URGENT_AFTER and "urgent" not in done:
            f["reminded"] = now
        once("urgent", age >= URGENT_AFTER)
        once("restart_service", "email" in done)   # last: this ends the process
        if steps or f["since"] != self.fault["since"]:
            self.store.update(fault={**f, "done": done})
        return steps
