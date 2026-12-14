# S100 SPI ROW/DS sweep (LOGIC_WRITE_PATTERN_MEMORY)

SPI frame, 24 bits, MSB first (from `SENSOR_ROW0DS0.sd`):

| bit | 23 | 22..17 | 16..11 | 10..6 | 5..0 |
|---|---|---|---|---|---|
| value | 1 (write) | 0 | ROW 0..59 (0b000000..0b111011) | 0 | DS 0..47 (0b000000..0b101111) |

Files: `SENSOR_ROW_DS.prj/.prg/.sd/.hed/.tim`. `gen_sd.py` rebuilds the pattern
(`--static ROW DS` writes a fixed pattern for debugging). `verify.py` emulates the
pattern writes for all 2880 combinations and checks the decoded SPI word.

Each SPI bit takes 2 pattern-memory words (setup + SCLK high, no `RPT`), as in
the updated `SENSOR_ROW0DS0.sd`. Each data bit is repeated 2 times:
6 bits x 2 = `BIT_COUNT=12`, range `LABEL ~ LABEL:11`. The triggers are `SYS_PTN_TRIG1` (ROW_W)
and `SYS_PTN_TRIG2` (DS_W), so no spare pin is needed.
