| Operator | Trials | corpus-transfer detects | correct diagnosis | B1 counts | B2 strings | B3 raw diff |
|---|---:|---:|---:|---:|---:|---:|
| benign: ids reassigned + reordered | 200 | 0% (false alarm) | – | 0% | 0% | 100% |
| benign: document id dropped | 200 | 0% (false alarm) | – | 0% | 0% | 100% |
| drop span | 200 | 100% | 100% | 100% | 100% | 100% |
| shift span boundary | 200 | 100% | 100% | 0% | 100% | 100% |
| relabel span | 200 | 100% | 100% | 100% | 100% | 100% |
| duplicate span | 200 | 100% | 100% | 100% | 100% | 100% |
| reverse relation | 200 | 100% | 100% | 0% | 0% | 100% |
| rewire relation endpoint | 200 | 100% | 100% | 0% | 98% | 100% |
| relabel relation | 200 | 100% | 100% | 100% | 100% | 100% |
| drop relation | 200 | 100% | 100% | 100% | 100% | 100% |
| insert character in text | 200 | 100% | 100% | 0% | 0% | 100% |
| NFD -> NFC text | 200 | 100% | 100% | 0% | 0% | 100% |
| CRLF -> LF text | 200 | 100% | 100% | 0% | 0% | 100% |
| UTF-16 offsets | 200 | 100% | 100% | 0% | 0% | 100% |

Corpus: {'documents': 300, 'spans': 1782, 'relations': 1035}; median verification time per document: 0.18 ms. For benign operators every detection is a false alarm.
