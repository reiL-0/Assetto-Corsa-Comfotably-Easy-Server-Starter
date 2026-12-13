import ghidra.app.script.GhidraScript;
import ghidra.program.model.data.*;
import java.io.*;
import java.util.*;

public class ExportFields extends GhidraScript {
    @Override
    public void run() throws Exception {
        StringBuilder sb = new StringBuilder();
        Iterator<Structure> it = currentProgram.getDataTypeManager().getAllStructures();
        while (it.hasNext()) {
            Structure s = it.next();
            String n = s.getName();
            boolean full = n.equals("CarRaceInfo") || n.equals("ClientRemoteCarDef") || n.equals("DriverInfo");
            boolean some = n.equals("CarAvatar") || n.equals("Car") || n.equals("NetCarStateProvider") || n.equals("Sim") || n.equals("ACClient");
            if (!full && !some) continue;
            sb.append("\nSTRUCT ").append(s.getPathName()).append(" size=").append(s.getLength()).append('\n');
            for (DataTypeComponent c : s.getDefinedComponents()) {
                String f = c.getFieldName() == null ? "" : c.getFieldName();
                if (full || f.toLowerCase().matches(".*(id|session|slot|index|guid|spawn|local|user|player).*"))
                    sb.append(String.format("  +0x%x  %s  %s (%d)\n", c.getOffset(), f, c.getDataType().getName(), c.getLength()));
            }
        }
        try (PrintWriter w = new PrintWriter(new File("/tmp/claude-1000/s/806564191236/scratchpad/ghidra_acs/fields.txt"), "UTF-8")) { w.print(sb); }
    }
}
