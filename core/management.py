"""
<copyright company="Aspose" file="core/management.py">
  Copyright (c) 2026 Aspose.Cells Cloud
</copyright>
<summary>
 Permission is hereby granted, free of charge, to any person obtaining a copy
 of this software and associated documentation files (the "Software"), to deal
 in the Software without restriction, including without limitation the rights
 to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
 copies of the Software, and to permit persons to whom the Software is
 furnished to do so, subject to the following conditions:

 The above copyright notice and this permission notice shall be included in all
 copies or substantial portions of the Software.

 THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
 IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
 FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
 AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
 LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
 OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
 SOFTWARE.
</summary>
"""

from asposecellscloud.requests import GetSpreadsheetStructureRequest, GetStructureInRemoteSpreadsheetRequest

from core import storage
from core.utils.cloud import call_cloud
from core.utils.spreadsheet_util import decode_base64_payload, get_cells_cloud_client


def get_structure_with_file_uuid(file_uuid: str) -> str:
    handle = storage.resolve(file_uuid)
    request = GetStructureInRemoteSpreadsheetRequest(handle["name"], folder=handle["folder"])
    return call_cloud(get_cells_cloud_client().get_structure_in_remote_spreadsheet, request)


def get_spreadsheet_structure(spreadsheet_b64string: str) -> str:
    request = GetSpreadsheetStructureRequest(
        decode_base64_payload(spreadsheet_b64string, "spreadsheet_b64string"))
    return call_cloud(get_cells_cloud_client().get_spreadsheet_structure, request)
