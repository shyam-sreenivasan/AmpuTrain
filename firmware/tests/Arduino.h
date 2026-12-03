#pragma once
#include <stdint.h>
#include <stddef.h>
#include <deque>
#include <string>
#define A0 14
#define A1 15
#define LOW 0
#define OUTPUT 1
#define INPUT 0
uint32_t micros();
void analogWrite(uint8_t, int);
void digitalWrite(uint8_t, int);
void pinMode(uint8_t, int);
int analogRead(uint8_t);
class MockSerial {
public:
  std::deque<char> incoming;
  std::string outgoing;
  void begin(unsigned long) {}
  int available() {return (int)incoming.size();}
  int read(){int c=incoming.front();incoming.pop_front();return c;}
  int availableForWrite(){return 63;}
  size_t write(uint8_t c){outgoing.push_back((char)c);return 1;}
  void inject(const std::string &s){for(char c:s) incoming.push_back(c);}
};
extern MockSerial Serial;
