#!/bin/bash
# oc apply, but a rejected Secret must not end up in the public log: oc prints the
# whole object in its error, so cut every error line where the object starts.
set -o pipefail
{ oc apply -f "$1" 2>&1 >&3 | sed -E 's/(\{|map\[).*/[hidden]/' >&2; } 3>&1
