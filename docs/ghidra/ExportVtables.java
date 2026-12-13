import ghidra.app.script.GhidraScript;
import ghidra.program.model.symbol.*;
import ghidra.program.model.address.*;
import ghidra.program.model.mem.*;
import java.io.*;

/** Vtable addresses of the classes the pit-box patch scans for, and the PE header fields that identify the exe build. */
public class ExportVtables extends GhidraScript {
    @Override
    public void run() throws Exception {
        StringBuilder sb = new StringBuilder();
        Memory m = currentProgram.getMemory();
        Address base = currentProgram.getImageBase();
        long lfanew = m.getInt(base.add(0x3c)) & 0xffffffffL;
        sb.append(String.format("lfanew 0x%x\nTimeDateStamp 0x%x\nSizeOfImage 0x%x\nChecksum 0x%x\nDllCharacteristics 0x%x\n",
            lfanew, m.getInt(base.add(lfanew + 8)), m.getInt(base.add(lfanew + 24 + 56)), m.getInt(base.add(lfanew + 24 + 64)), m.getShort(base.add(lfanew + 24 + 70)) & 0xffff));
        SymbolIterator si = currentProgram.getSymbolTable().getAllSymbols(true);
        while (si.hasNext()) {
            Symbol s = si.next();
            String n = s.getName();
            if (n.startsWith("??_7Sim@@") || n.startsWith("??_7CarAvatar@@") || n.startsWith("??_7Car@@") || n.startsWith("??_7PitStop@@") || n.startsWith("??_7ACClient@@")) {
                long first = m.getLong(s.getAddress());
                sb.append(String.format("%s  at %s  first_qword=0x%x\n", n, s.getAddress(), first));
            }
        }
        try (PrintWriter w = new PrintWriter(new File("/tmp/claude-1000/s/806564191236/scratchpad/ghidra_acs/vtables.txt"), "UTF-8")) { w.print(sb); }
        println(sb.toString());
    }
}
