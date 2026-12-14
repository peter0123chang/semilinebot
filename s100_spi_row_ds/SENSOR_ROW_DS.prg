
@@HISTORY
  REVISION = V1;
  DATE     = 2026/12/14;
  DESCRIPTION
    SPI register write sweep using LOGIC_WRITE_PATTERN_MEMORY.
    24-bit frame (MSB first): bit[23]=1 (write), bit[16:11]=ROW, bit[5:0]=DS.
    ROW = 0b000000 ~ 0b111011 (0~59), DS = 0b000000 ~ 0b101111 (0~47).
    Pattern SENSOR_ROW_DS.sd:
      ROW_W ~ ROW_W:23 -> bit16~bit11 on MOSI, 4 cycles per bit, PTN_TRIG 0001 (SYS_PTN_TRIG1)
      DS_W  ~ DS_W:23  -> bit5~bit0   on MOSI, 4 cycles per bit, PTN_TRIG 0010 (SYS_PTN_TRIG2)
    Every SPI bit is 4 memory words (2 setup + 2 SCLK high), so each data
    bit is repeated 4 times in the write data: 6 bits x 4 = BIT_COUNT 24.
  END_DESCRIPTION

@@END_HISTORY

char msg[256];
int  SHOW_LOG = 1;   //1: print ROW/DS of every frame, 0: silent

@@START_UP

@@END_START_UP


@@EOT

@@END_EOT


@@BOOKING

  SPI_ROW_DS_SWEEP;

@@END_BOOKING


@@UNBOOKING

@@END_UNBOOKING


@@PLAN SPI_ROW_DS_SWEEP
  SITE_SEQUENCE = OFF;
  GO_THROUGH = ON;
  DISABLE_BY_MARK_NO = NULL;
  ENABLE_BY_MARK_NO = NULL;

  LOGIC_SET_DRV_LEVEL(ALLPINS, 3V, 0V, 1.5V, VR0);   //adjust to sensor VDDIO
  LOGIC_SET_CMP_LEVEL(ALLPINS, 1.5V, 1.5V, VR0);
  WAIT(3MS);

  int row, ds, k, r;
  int row_data, ds_data;

  for(row=0; row<=0x3B; row++)            //ROW 0b000000 ~ 0b111011
  {
    //ROW[5:0] -> bit16~bit11, each bit x4 cycles, MSB first
    row_data = 0;
    for(k=5; k>=0; k--)
      for(r=0; r<4; r++)
        row_data = (row_data<<1) | ((row>>k)&1);

    LOGIC_WRITE_PATTERN_MEMORY(SENSOR_ROW_DS:ROW_W, SENSOR_ROW_DS:ROW_W:23, MOSI, row_data, BIT_COUNT=24, SERIAL, TRIG_PINNAME=SYS_PTN_TRIG1, MSB_LSB, DATA1=1, DATA0=0);

    for(ds=0; ds<=0x2F; ds++)             //DS 0b000000 ~ 0b101111
    {
      //DS[5:0] -> bit5~bit0, each bit x4 cycles, MSB first
      ds_data = 0;
      for(k=5; k>=0; k--)
        for(r=0; r<4; r++)
          ds_data = (ds_data<<1) | ((ds>>k)&1);

      LOGIC_WRITE_PATTERN_MEMORY(SENSOR_ROW_DS:DS_W, SENSOR_ROW_DS:DS_W:23, MOSI, ds_data, BIT_COUNT=24, SERIAL, TRIG_PINNAME=SYS_PTN_TRIG2, MSB_LSB, DATA1=1, DATA0=0);

      if(SHOW_LOG)
      {
        sprintf(msg, "ROW=%2d DS=%2d SPI=0x%06X", row, ds, (1<<23)|(row<<11)|ds);
        WRITELN(msg);
      }

      RUN_PATTERN(SENSOR_ROW_DS:ST, SENSOR_ROW_DS:SP, 1, 1);

      //--- per-setting measurement goes here (e.g. read sensor / PMU) ---
    }
  }

  LOGIC_SET_DRV_LEVEL(ALLPINS, 0V, 0V, 0V, VR0);
  LOGIC_SET_CMP_LEVEL(ALLPINS, 0V, 0V, VR0);
  WAIT(3MS);

  CONDITION
  IF_FAIL
    REJECT_BIN=2;

@@END_PLAN
