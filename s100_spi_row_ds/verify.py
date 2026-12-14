import itertools, re, subprocess, os, tempfile, shutil, sys
here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, here); import gen_sd
def lines(p): return [l for l in open(p).read().replace('\r','').split('\n')]
base = lines(os.path.join(here, 'SENSOR_ROW_DS.sd'))
idx = {l.split(':')[0]: i for i, l in enumerate(base) if re.match(r'^(ROW_W|DS_W):', l)}
def dup2(v): return ''.join(c*2 for c in format(v, '06b'))
def strip(l): return re.sub(r'^\w+:', '', l).split(';')[0].strip()
tmp = tempfile.mkdtemp(); os.chdir(tmp)
for row, ds in itertools.product(range(60), range(48)):
    pat = list(base)
    for lab, data in (('ROW_W', dup2(row)), ('DS_W', dup2(ds))):
        for j, b in enumerate(data):  # MSB_LSB, MOSI is column 1
            i = idx[lab] + j; v = list(strip(pat[i])); v[1] = b; pat[i] = ''.join(v)
    gen_sd.build(row, ds, dynamic=False, name='s')
    ref = lines('s.sd')
    got = [strip(l) for l in pat if not l.startswith(('HEAD','MISO','END','@@',' //','   X')) or not strip(l)]
    exp = [strip(l) for l in ref if not l.startswith(('HEAD','MISO','END','@@',' //','   X')) or not strip(l)]
    assert got == exp, (row, ds)
    # decode MOSI on SCLK rising edges
    word = 0; prev = '0'
    for v in exp:
        if len(v) == 6 and v[3] == '0' and prev == '0' and v[2] == '1': word = word << 1 | int(v[1])
        if len(v) == 6: prev = v[2]
    assert word == (1 << 23) | (row << 11) | ds, (row, ds, hex(word))
shutil.rmtree(tmp); print('OK: all 2880 ROW/DS frames verified')
