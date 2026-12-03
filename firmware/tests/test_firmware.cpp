#include "Arduino.h"
#include <iostream>
#include <string>
#include <vector>
#include <assert.h>
MockSerial Serial;
uint32_t currentUs=1000;
int motorPWM[2]={0,0};
uint32_t micros(){return currentUs;}
void analogWrite(uint8_t pin,int pwm){if(pin==5)motorPWM[0]=pwm;if(pin==6)motorPWM[1]=pwm;currentUs+=4;}
void digitalWrite(uint8_t,int){}
void pinMode(uint8_t,int){}
int analogRead(uint8_t pin){currentUs+=108;return pin==A0?235:187;}
#include "../bioe_controller/bioe_controller.ino"
void run(unsigned steps=60){for(unsigned i=0;i<steps;i++){loop();currentUs+=300;}}
std::string command(const char *cmd){Serial.outgoing.clear();Serial.inject(std::string(cmd)+"\n");run();return Serial.outgoing;}
void contains(const std::string&s,const std::string& fragment){if(s.find(fragment)==std::string::npos){std::cerr<<"EXPECTED: "<<fragment<<"\nGOT: "<<s<<std::endl;exit(1);}}
int main(){
  setup();run();
  contains(Serial.outgoing,"BOOT,1,");
  contains(command("CMD,1,DISCOVER"),"ACK,1,OK,E1|A0|DISABLED;E2|A1|DISABLED;M1|D5|DISABLED;M2|D6|DISABLED");
  contains(command("CMD,2,STATUS"),"M2_PWM=0"); // long status response cannot be truncated
  contains(command("CMD,3,ENABLE,E1"),"ACK,3,OK");
  contains(command("CMD,4,ENABLE,E2"),"STATE,");
  contains(command("CMD,5,ENABLE,M1"),"ACK,5,OK");
  contains(command("CMD,6,ENABLE,M2"),"ACK,6,OK");
  contains(command("CMD,7,PULSE,M1,60,500"),"M1,ON,153");
  assert(motorPWM[0]==153);
  contains(command("CMD,8,PULSE,M1,60,500"),"ACK,8,ERR,DEVICE_BUSY");
  contains(command("CMD,9,DISABLE,M1"),"M1,OFF,0");
  assert(motorPWM[0]==0);
  contains(command("CMD,10,SET_RATE,100"),"ACK,10,OK");
  contains(command("CMD,11,STREAM,START"),"SESSION,");
  auto v=command("CMD,12,MARK,RECORD_START");
  contains(v,"ACK,12,OK");contains(v,"RECORD_START");
  contains(v,"EMG,");
  contains(command("CMD,13,PULSE,M2,80,300"),"M2,ON,204");
  currentUs+=300100;run();
  assert(motorPWM[1]==0);
  contains(command("CMD,14,STREAM,STOP"),"ACK,14,OK");
  contains(command("CMD,15,DISABLE"),"ACK,15,OK");
  contains(command("CMD,16,ENABLE,E9"),"ACK,16,ERR,INVALID_DEVICE");
  contains(command("CMD,17,SET_MOTOR,M1,INTENSITY,150"),"ACK,17,ERR,INVALID_ARGUMENT");
  std::cout<<"Firmware protocol smoke tests PASS"<<std::endl;
}
