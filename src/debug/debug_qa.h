#ifndef DOSBOX_X_DEBUG_QA_H
#define DOSBOX_X_DEBUG_QA_H

#include <cstddef>
#include <cstdint>
#include <string>
#include <vector>

bool QA_Active();
void QA_Reset();
void QA_Idle();
void QA_InvalidateFrame();
void QA_Frame(unsigned width, unsigned height, unsigned bpp, unsigned pitch, const uint8_t *pixels,
              const uint8_t *palette, bool double_width, bool double_height);
bool QA_Command(const std::string &payload, std::vector<std::string> &reply);

#endif
