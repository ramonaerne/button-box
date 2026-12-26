# User manual draft (Signal channel box)

Status: text draft, parked 2026-12-26. Next: illustrated HTML page (six
IKEA-style panels, inline SVG, print CSS for 2x A4, "Save as PDF").

Open questions before drawing:
1. Does a green-hold reset keep the Signal link? (test on the Pi; expected yes)
2. Hotspot name/password differ per box: leave blank fields or a sticker.
3. Match enclosure colour/buttons? Name a contact or leave blank?
4. Footer per Hexis policy: "Illustrations and text drafted with AI assistance."
5. Language?

Panels: (1) plug in, jingle; (2) light blinks, tap, sound; (3) hold, speak,
release; (4) playback: whoosh = sent, press + bin = thrown away; (5) phone with
voice message and 🎧; (6) reset: unplug, hold green, plug in, 45 s.

---

## Your Button Box

**Two buttons, two Signal groups.** Green talks to one group, red to the other.
Everyone else just uses Signal on their phone.

**1. Plug it in**
Wait until the jingle plays. Then the box is ready.

**2. Listen**
- A light **blinks** when a new voice message arrives.
- It **stays on** while messages are waiting.
- **Tap** the button to hear them, oldest first.
- Tap again when nothing is waiting to hear the last message again.

**3. Talk**
- **Hold** the button and wait for the beep.
- Speak, then **let go**.
- The box plays your message back. Let it finish and it's sent (whoosh).
- Changed your mind? **Press during the playback** and it's thrown away.

**On the phones**
- Your message shows up in the Signal group as a voice message.
- A 🎧 on a message means the box has played it.

**What the lights mean**

| | |
|---|---|
| One light blinks | New message, tap to listen |
| One light on | Messages waiting |
| Both lights blink | The box needs setting up (see back) |

### Back: New Wi-Fi or starting over

1. **Unplug** the box.
2. **Hold green**, plug it back in, and **keep holding about 45 seconds**.
3. Both lights blink.
4. On your phone, join the Wi-Fi network **`<hotspot name>`**, password **`<password>`**.
5. Choose your home Wi-Fi and enter its password.
6. Open **`http://button-box-<id>.local/`**.
7. **Signal:** if it says *linked*, skip this step.
8. Check which group each button talks to, then press **Finish setup**.
9. The jingle plays and the lights stop blinking. Done!

**Both lights blink and you didn't reset?** The box has lost its Wi-Fi or its
Signal link. Call **`<name, phone number>`**.
