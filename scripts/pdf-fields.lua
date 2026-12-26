-- Read PDF strings using the PDF parser shipped with LuaTeX. Print each
-- string as hexadecimal bytes, or '-' for an absent property.
local document = assert(pdfe.open(arg[1]), "cannot open PDF")

local function field(dictionary, key)
    local kind, value, hexadecimal = pdfe.getfromdictionary(dictionary, key)
    if not kind then
        print("-")
        return
    end
    assert(kind == 6, key .. " must be a PDF string")
    if not hexadecimal then
        value = value:gsub(".", function(byte)
            return string.format("%02x", byte:byte())
        end)
    end
    print(value)
end

field(assert(pdfe.getcatalog(document), "missing PDF Catalog"), "Lang")
local info = assert(pdfe.getinfo(document), "missing PDF Info dictionary")
field(info, "CreationDate")
field(info, "ModDate")
pdfe.close(document)
