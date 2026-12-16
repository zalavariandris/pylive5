{
  "version": 5,
  "strategy": "StagedGraphExecutorStrategy",
  "script": "from vfxops.image.io import read_image\nfrom vfxops.image.file_sequence import FileSequence\nfrom pathlib import Path\ndef ReadVideo(self, path:Path):\n    seq = FileSequence.from_single_frame(path)\n    def render(frame: int):\n        return imread(frame_path)\n    return render",
  "graph": {
    "nodes": {
      "Azure Alligator": {
        "__operator__": "ReadVideo"
      }
    }
  }
}