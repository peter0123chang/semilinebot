#!/usr/bin/env python3
"""Generate the S100 SPI pattern SENSOR_ROW_DS.sd (and optional static copies).

24-bit SPI frame, MSB first, sampled on SCLK rising edge (from SENSOR_ROW0DS0.sd):
  bit[23]    = 1   -> write register
  bit[16:11] = ROW (0..59, 0b000000..0b111011)
  bit[5:0]   = DS  (0..47, 0b000000..0b101111)
  all other bits = 0

Pin order: MISO,MOSI,SCLK,CSB,OSC,RST
The frame part of the original "RPT 2" vectors is written out as 2 explicit
lines so every pattern-memory word maps to exactly one cycle, which is what
LOGIC_WRITE_PATTERN_MEMORY counts with LABEL:N.

Usage:
  python3 gen_sd.py                 -> SENSOR_ROW_DS.sd (ROW=0, DS=0, dynamic base)
  python3 gen_sd.py --static 59 47  -> SENSOR_ROW59DS47.sd (fixed data, for debug)
"""
import sys

ROW_BITS = range(16, 10, -1)   # 16..11
DS_BITS = range(5, -1, -1)     # 5..0
RPT = 2                        # original RPT count per half bit


def frame_word(row, ds):
    assert 0 <= row <= 0b111011 and 0 <= ds <= 0b101111
    return (1 << 23) | (row << 11) | ds


def build(row=0, ds=0, dynamic=True, name="SENSOR_ROW_DS"):
    word = frame_word(row, ds)
    out = ["HEAD[PIN_NAME]:", "MISO,MOSI,SCLK,CSB,OSC,RST;", "END_HEAD;", "",
           "@@PATTERN_DEFINE",
           " //MMSCOR", " //IOCSSS", " //SSLBCT", " //OIK"]
    out += ["   XXXXXX;//DUMMY"] * 4
    out.append("ST:L001X0; RPT 5;//CSB=1, RST=0 (reset)")
    out.append("L001X1; RPT 10;//RST=1 release reset, CSB=1 idle")
    for bit in range(23, -1, -1):
        b = (word >> bit) & 1
        if bit in ROW_BITS:
            trig, tag, start = " PTN_TRIG 0001;", "ROW", 16
        elif bit in DS_BITS:
            trig, tag, start = " PTN_TRIG 0010;", "DS", 5
        else:
            trig, tag, start = "", "", None
        if not dynamic:
            trig = ""
        lines = [f"L{b}00X1;"] * RPT + [f"L{b}10X1;"] * RPT   # setup, SCLK high
        for i, v in enumerate(lines):
            label = ""
            if dynamic and i == 0 and bit == start:
                label = "ROW_W:" if tag == "ROW" else "DS_W:"
            note = f"//bit{bit}" + (f" {tag}[{bit - (11 if tag == 'ROW' else 0)}]" if tag else "")
            if bit == 23:
                note += " W=1"
            note += " setup" if i < RPT else " SCLK rise"
            out.append(f"{label}{v}{trig}{note}")
    out += ["L000X1;"] * RPT
    out += ["L100X1;"] * RPT
    out.append("L101X1; RPT 20;//CSB=1 end of frame")
    out.append("SP:L101X1;")
    out.append("L101X1;CONT;")
    out += ["", "@@END_PATTERN_DEFINE", ""]
    with open(f"{name}.sd", "w", newline="\r\n") as f:
        f.write("\n".join(out))
    print(f"wrote {name}.sd  frame=0x{word:06X} ({word:024b})")


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--static":
        r, d = int(sys.argv[2], 0), int(sys.argv[3], 0)
        build(r, d, dynamic=False, name=f"SENSOR_ROW{r}DS{d}")
    else:
        build()
