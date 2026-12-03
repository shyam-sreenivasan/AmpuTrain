"""BIOE serial contract v1: newline-terminated ASCII, comma-delimited fields.
Command: CMD,id,OP[,arg...]
Reply:   ACK,id,OK[,fields...] or ACK,id,ERR,CODE
Async:   BOOT,1,boot_id | EMG,t_us,seq,E1,adc | MOTOR,t_us,M1,ON,pwm |
         MARK,t_us,RECORD_START | STATE,t_us,E1,ENABLED | SESSION,t_us,START
All timings originate on device. t_us is a uint32 micros() timestamp (wraps).
The serial link is shared; command ACKs may interleave with events.
"""
PINS = {'E1':'A0','E2':'A1','M1':'D5','M2':'D6'}
EMGS=('E1','E2'); MOTORS=('M1','M2')
PROTOCOL_VERSION=1


def parse(line):
    parts=line.strip().split(',')
    if not parts or not parts[0]: raise ValueError('Empty frame')
    tag=parts[0]
    if tag=='ACK' and len(parts)>=4:
        if parts[2] not in ('OK','ERR'):raise ValueError('Bad ack')
        return {'type':'ack','id':int(parts[1]),'ok':parts[2]=='OK','fields':parts[3:]}
    if tag=='ACK' and len(parts)==3 and parts[2]=='OK':
        return {'type':'ack','id':int(parts[1]),'ok':True,'fields':[]}
    if tag=='BOOT' and len(parts)==3:return {'type':'boot','version':int(parts[1]),'boot_id':parts[2]}
    if tag=='EMG' and len(parts)==5:
        return {'type':'emg','t_us':int(parts[1]),'seq':int(parts[2]),'device':parts[3],'value':int(parts[4])}
    if tag=='CAL' and len(parts)==6:
        return {'type':'calibration','t_us':int(parts[1]),'device':parts[2],'min':int(parts[3]),'max':int(parts[4]),'threshold':int(parts[5])}
    if tag=='EMG_STATE' and len(parts)==6:
        return {'type':'emg_state','t_us':int(parts[1]),'e1_active':int(parts[2]),'e1_amp':int(parts[3]),'e2_active':int(parts[4]),'e2_amp':int(parts[5])}
    if tag=='MOTOR' and len(parts)==5:
        return {'type':'motor','t_us':int(parts[1]),'device':parts[2],'event':parts[3],'pwm':int(parts[4])}
    if tag=='MARK' and len(parts)==3:return {'type':'marker','t_us':int(parts[1]),'event':parts[2]}
    if tag=='STATE' and len(parts)==4:return {'type':'state','t_us':int(parts[1]),'device':parts[2],'status':parts[3]}
    if tag=='SESSION' and len(parts)==3:return {'type':'session','t_us':int(parts[1]),'event':parts[2]}
    raise ValueError('Unknown or malformed frame: '+line[:100])
