"""Group decode routes into one pair of batched matmuls. Keep eager prefill."""

import torch


def grouped(self, x, indices, weights):
    if len(x) > 64:
        return self.reference(x, indices, weights)
    n, k = indices.shape
    count = self.num_experts
    flat = indices.flatten().long()
    counts = torch.zeros(count + 1, device=x.device, dtype=torch.long)
    counts.scatter_add_(0, flat, torch.ones_like(flat))
    width = max(1, int(counts.max()))
    starts = counts.cumsum(0) - counts
    order = flat.argsort(stable=True)
    slots = flat * width + order.argsort() - starts[flat]
    packed = x.new_zeros(((count + 1) * width, x.shape[-1]))
    packed[slots] = x.repeat_interleave(k, dim=0)
    hidden = torch.bmm(
        packed.view(count + 1, width, -1)[:-1], self.gate_up_proj.transpose(1, 2)
    )
    result = torch.bmm(self._apply_gate(hidden), self.down_proj.transpose(1, 2))
    packed[: count * width] = result.flatten(0, 1)
    packed[count * width :] = 0
    contributions = (packed[slots].view(n, k, -1) * weights[..., None]).float()
    ordered = contributions.gather(
        1, indices.argsort(1).unsqueeze(-1).expand_as(contributions)
    )
    total = ordered[:, 0]
    for i in range(1, k):
        total = total + ordered[:, i]
    return total.to(x.dtype)


def install(model):
    modules = [m for m in model.modules() if type(m).__name__ == "Inkling2LoopExperts"]
    if len(modules) != 24:
        raise ValueError("expert coverage")
    for m in modules:
        if hasattr(m, "reference"):
            continue
        m.reference = m.forward
        m.forward = grouped.__get__(m)
