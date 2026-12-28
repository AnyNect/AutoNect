# Kaggle GPU training (fetched on demand)

Read this file (attach it) before using the kaggle skill. The skill is
still wired: the kaggle / queuekaggle fence works, the parser knows the
language, and src/skills/kaggle.py handles it. It is simply not
advertised in the system prompt any more.

## Fence form

    ```kaggle
    kernels list -m
    ```

    ```queuekaggle
    kernels push -p <folder> --accelerator NvidiaTeslaT4
    ```

Payload = kaggle CLI arguments (split with shlex, passed as argv, no
shell). Long runs: prefix with queue so the job survives the tab.

## Remote GPU flow

1. kaggle kernels list -m -> owner/slug.
2. Write train.py + kernel-metadata.json. Required keys:
   id (owner/slug), title, code_file, language (python), kernel_type
   (script), is_private, enable_gpu, enable_internet, dataset_sources,
   competition_sources, kernel_sources, model_sources.
   Booleans are the STRINGS "true"/"false", not JSON booleans.
   Helpers: kaggle.build_kernel_metadata(...), kaggle.write_kernel_dir(...).
3. queuekaggle: kernels push -p <folder> --accelerator NvidiaTeslaT4
4. Poll + fetch in the SAME background job:

       while kaggle kernels status <owner>/<slug> | grep -qiE 'queued|running'; do sleep 60; done
       kaggle kernels status <owner>/<slug>
       kaggle kernels output <owner>/<slug> -p <outdir> --file-pattern '\.csv$'

Accelerators: NvidiaTeslaT4 (free default), NvidiaTeslaP100,
NvidiaTeslaA100, NvidiaL4, NvidiaH100. enable_internet=true unless the
kernel is fully offline.

## Handy helpers

- kaggle.flatten_kernel_log(raw, max_chars=...) -- the CLI writes one
  pretty-printed JSON array (not JSON-lines); this flattens it and
  truncates from the tail.
- kaggle.read_kernel_log(path) -- clean error dict on a missing file.
