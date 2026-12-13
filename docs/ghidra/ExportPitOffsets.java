import ghidra.app.script.GhidraScript;
import ghidra.program.model.data.*;
import ghidra.program.model.symbol.*;
import ghidra.program.model.listing.*;
import ghidra.program.model.address.*;
import java.io.*;
import java.util.*;

/**
 * Prints, for the pit-box patch of HLH Banners (see memory pit-box-reassign-client-patch-2026-12-13):
 *  - the exe's MD5 and image base (to check it is the acs.exe the offsets are for),
 *  - every structure that has a member called pitPosition (Car, CarAvatar, PitStop...) with its offset, type and the structure's size,
 *  - the offsets of the members that lead to them (sim, physics, raceInfo, pitStop, cars...),
 *  - the global (data) symbols whose name or type mentions Sim / ACClient, which are the roots of the pointer chain.
 * Run in the acs.exe project: Script Manager > ExportPitOffsets. The text goes to the console and to OUT below.
 */
public class ExportPitOffsets extends GhidraScript {
    static final String OUT = "/tmp/claude-1000/s/806564191236/scratchpad/ghidra_acs/pit_offsets.txt";
    static final String[] FIELDS = {"pitPosition", "sim", "physics", "ksPhysics", "raceInfo", "pitStop", "pitstop", "cars", "car", "client", "track"};

    @Override
    public void run() throws Exception {
        StringBuilder sb = new StringBuilder();
        sb.append("MD5 ").append(currentProgram.getExecutableMD5()).append('\n');
        sb.append("ImageBase ").append(currentProgram.getImageBase()).append('\n');
        DataTypeManager dtm = currentProgram.getDataTypeManager();
        Iterator<Structure> it = dtm.getAllStructures();
        while (it.hasNext()) {
            Structure s = it.next();
            boolean has = false;
            for (DataTypeComponent c : s.getDefinedComponents()) if ("pitPosition".equals(c.getFieldName())) has = true;
            String n = s.getName();
            if (!has && !n.equals("Car") && !n.equals("CarAvatar") && !n.equals("PitStop") && !n.equals("Sim") && !n.equals("CarRaceInfo")) continue;
            sb.append("\nSTRUCT ").append(s.getPathName()).append(" size=").append(s.getLength()).append('\n');
            for (DataTypeComponent c : s.getDefinedComponents()) {
                String f = c.getFieldName() == null ? "" : c.getFieldName();
                boolean want = false;
                for (String w : FIELDS) if (f.equals(w)) want = true;
                if (want || c.getDataType().getName().matches(".*(Sim|CarAvatar|PitStop|Car|CarRaceInfo|ACClient|TrackAvatar).*"))
                    sb.append(String.format("  +0x%x  %s  %s (%d bytes)\n", c.getOffset(), f, c.getDataType().getName(), c.getLength()));
            }
        }
        sb.append("\nGLOBALS (roots of the pointer chain)\n");
        SymbolTable st = currentProgram.getSymbolTable();
        SymbolIterator si = st.getAllSymbols(true);
        while (si.hasNext() && !monitor.isCancelled()) {
            Symbol sym = si.next();
            if (sym.getSymbolType() != SymbolType.LABEL) continue;
            Data d = currentProgram.getListing().getDataAt(sym.getAddress());
            if (d == null) continue;
            String nm = sym.getName(), ty = d.getDataType().getName();
            if (nm.matches("(?i).*(sim|acclient).*") || ty.matches(".*(Sim|ACClient).*"))
                sb.append(String.format("  %s  %s  %s  refs=%d\n", sym.getAddress(), nm, ty, sym.getReferenceCount()));
        }
        sb.append("\nWHO WRITES pitPosition: functions that call setSpawnPositionIndex / getSpawnPosition\n");
        FunctionIterator fi = currentProgram.getFunctionManager().getFunctions(true);
        while (fi.hasNext()) {
            Function f = fi.next();
            String nm = f.getName();
            if (nm.equals("setSpawnPositionIndex") || nm.equals("getSpawnPosition") || nm.equals("getSpawnPositionIndex"))
                sb.append(String.format("  %s  %s::%s  callers=%d\n", f.getEntryPoint(), f.getParentNamespace().getName(), nm, f.getSymbol().getReferenceCount()));
        }
        File out = new File(OUT);
        out.getParentFile().mkdirs();
        try (PrintWriter w = new PrintWriter(out, "UTF-8")) { w.print(sb); }
        println(sb.toString());
        println("WROTE " + OUT);
    }
}
