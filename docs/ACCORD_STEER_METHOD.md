# 2017 Accord (9G): one branch, three steering methods

Branch `accord-combined-7.1.2` (StarPilot 7.1.2, `38d83cf8bb`) carries all three ways the car can steer. One param picks
the method; it is read once when the car starts (steerControlType, the panda safety word and the controllers can not
change while driving).

| `HondaSteerMethod` | hardware | what openpilot sends | source branch |
|---|---|---|---|
| `ti` | Torque Interceptor board | 0x249 TI_STEERING_CONTROL (torque); 0xE4 with zero torque | `accord-ti-7.1.0` |
| `ssv3` | SSV3 serial-steering board | torque 0xE4 + the SSV3 option nibble (byte 2 bits 0-3) | `accord-ti-7.1.0` (SSV3 path) |
| `angle` | T2F angle-mode EPS (V15-CHOPSRC) | 0xE4 angle frames, protocol v3 (0x4C DRIVE / 0x0D STANDBY, byte 3 tele / codes) | `accord-e4-angle-lowspeed-7.1.0` |

## Picking the method

```
echo -n ti    > /data/params/d/HondaSteerMethod   # or ssv3 / angle
```

then restart the car (or reboot the comma). The head unit's TI <-> SSV3 board switch (Galaxy `/api/hud/steeringBoard`)
also sets it. There is no Galaxy settings row for it yet.

Unset (first start after installing): the branch derives it from the params the car already had (T2F angle EPS declared
-> `angle`, else TI switch on -> `ti`, else `ssv3`) and stores it.

## How it works

- `openpilot/starpilot/car/honda/steer_method.py` runs in card before anything reads the steering params and writes the
  params each source branch already reads: `ti` = `TorqueInterceptorEnabled=1`, `AccordSteeringBoard=ti` (forced: a
  missing TI fails safe instead of falling back to the SSV3), `HondaAccordT2FAngleEps=0`; `ssv3` = TI off,
  `HondaAccordT2FAngleEps=0`; `angle` = TI off, `HondaAccordT2FAngleEps=1`, `HondaMepsAngleMode=1`. So every method runs
  its source branch's own steering code unchanged.
- Panda (`opendbc/safety/modes/honda.h`, `honda_nidec_init`): two exclusive bits on the Nidec word. Angle bit (4096) =
  angle rules (bit 15 is then an angle-profile bit and the TI stays off). TI bit (32768) without the angle bit = 0x249 in
  the TX table (`honda_ti.h`). Neither = torque rules; on the SSV3 words (4 / 36 / 548) byte 2 may carry the option
  nibble but never bits 6:4 (so the angle DRIVE frame 0x4C, which latches the build-6 board off, can not pass). On the TI
  word an angle-setpoint frame (ARM 2) is refused.
- Mismatch guard (`opendbc/car/honda/steer_method.py`, carstate): a method that does not match CarParams, or an unknown
  value, raises steerFaultPermanent with the reason on the "LKAS Fault" alert. `ssv3` with no SSV3 board on the bus for
  3 s, or with the board latched off by an angle drive in this power cycle, raises steerFaultTemporary with the reason. A
  TI that never answers is named the same way (carstate already faults it).

## Tuning

Lateral CarParams and controller constants are those of each method's source branch (the Accord 9G
`tireStiffnessFactor` 0.83 applies in angle mode only; TI / SSV3 keep 1.0). Longitudinal tuning is the angle branch's
current tune for every method (long delay 0.40 s, wind hold 1.7, low-speed gas cap); `accord-ti-7.1.0` still has the older
0.30 s / 2.3.
