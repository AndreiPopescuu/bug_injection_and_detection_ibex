// Spike MMIO plugin reproducing the FLAT_MEM harness regions that plain Spike
// RAM cannot express. One device per region:
//   --device=hmem,<base>,rom:<size>:<file>   read-only, contents from <file> (raw LE words),
//                                            stores fault (store access fault)
//   --device=hmem,<base>,sig:<size>:<file>   RAM; the x1..x31 signature slots
//                                            (offsets 4..124) are rewritten to <file> on every store
//   --device=hmem,<base>,hpage:<size>        RAM, except [0x800,0xF20) which faults
//                                            (harness bus-error + MMIO window in page 0xFFFFF000)
// Accesses beyond <size> fault (Spike routes every address up to the next device here).
#include <riscv/mmio_plugin.h>

#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <string>
#include <vector>

struct hmem {
  std::string kind, path;
  std::vector<uint8_t> m;

  explicit hmem(const std::string& args) {
    size_t a = args.find(':'), b = args.find(':', a + 1);
    kind = args.substr(0, a);
    size_t size = std::strtoull(args.substr(a + 1, b == std::string::npos ? std::string::npos : b - a - 1).c_str(), nullptr, 0);
    if (b != std::string::npos) path = args.substr(b + 1);
    m.assign(size, 0);
    if (kind == "rom") {
      std::ifstream f(path, std::ios::binary);
      f.read(reinterpret_cast<char*>(m.data()), m.size());
    }
  }

  bool fault(reg_t addr, size_t len) const {
    if (addr + len > m.size()) return true;
    if (kind == "hpage" && addr + len > 0x800 && addr < 0xF20) return true;
    return false;
  }

  bool load(reg_t addr, size_t len, uint8_t* bytes) {
    if (fault(addr, len)) return false;
    std::memcpy(bytes, &m[addr], len);
    return true;
  }

  bool store(reg_t addr, size_t len, const uint8_t* bytes) {
    if (kind == "rom" || fault(addr, len)) return false;
    std::memcpy(&m[addr], bytes, len);
    if (kind == "sig" && addr < 128 && addr + len > 4) {
      FILE* f = std::fopen(path.c_str(), "wb");
      if (f) {
        std::fwrite(&m[4], 1, 124, f);
        std::fclose(f);
      }
    }
    return true;
  }
};

static mmio_plugin_registration_t<hmem> hmem_registration("hmem");
