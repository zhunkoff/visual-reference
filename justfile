python := env_var_or_default("PYTHON", "python3")
export BASE_PATH := env_var_or_default("BASE_PATH", "/visual-reference")

# Build the bilingual site and downloads.
build:
    {{quote(python)}} scripts/site.py build

# Check the generated site and downloads.
check:
    {{quote(python)}} scripts/site.py check
